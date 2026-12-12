# -*- coding: utf-8 -*-
"""通用连接导入导出弹窗（模型服务 / 数据中心数据库 / 日志排查 SSH 服务器）。

本模块属于 ``ui/`` 层，仅依赖 ``tools.connection_transfer`` 与 ``ui/`` 组件，
绝不导入 ``panels``；所有文件选择均通过 ``ui.file_dialog`` 执行。
"""

from __future__ import annotations

from datetime import datetime
import os
from typing import Iterable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.connection_transfer import (
    ALL_CATEGORIES,
    BUNDLE_FILE_EXT,
    BundleInspection,
    CATEGORY_DATABASES,
    CATEGORY_MODELS,
    CATEGORY_SSH_SERVERS,
    CONFLICT_OVERWRITE,
    CONFLICT_RENAME,
    CONFLICT_SKIP,
    ConnectionTransferError,
    ImportResult,
    MIN_PASSPHRASE_LENGTH,
    MODE_ENCRYPTED,
    MODE_SANITIZED,
    PreviewItem,
    StoreAdapters,
    apply_bundle_import,
    export_connections_to_file,
    inspect_bundle_file,
    list_exportable_connections,
    unlock_bundle_inspection,
)
from ui.confirm_dialog import confirm_action, show_error, show_info, show_warning
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry, size_dialog_button
from ui.file_dialog import get_open_file_name, get_save_file_name


_CATEGORY_LABELS = {
    CATEGORY_MODELS: ('模型服务连接', 'Model services'),
    CATEGORY_DATABASES: ('数据中心数据库连接', 'Data Center databases'),
    CATEGORY_SSH_SERVERS: ('日志排查 SSH 服务器', 'Log Inspect SSH servers'),
}

_ROLE_CATEGORY = Qt.ItemDataRole.UserRole + 1
_ROLE_ITEM_ID = Qt.ItemDataRole.UserRole + 2
_ROLE_CONFLICT = Qt.ItemDataRole.UserRole + 3


def _cat_label(category: str, zh: bool) -> str:
    pair = _CATEGORY_LABELS.get(category)
    if not pair:
        return category
    return pair[0] if zh else pair[1]


def _make_password_row(placeholder: str, zh: bool, parent: QWidget | None = None) -> tuple[QWidget, QLineEdit, QPushButton]:
    box = QWidget(parent)
    row = QHBoxLayout(box)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    edit = QLineEdit(box)
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    edit.setPlaceholderText(placeholder)
    toggle = QPushButton('显示' if zh else 'Show', box)
    toggle.setCheckable(True)
    toggle.setAutoDefault(False)
    apply_button(toggle, 'ghost', compact=True)

    def _on_toggle(checked: bool) -> None:
        edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        toggle.setText(('隐藏' if checked else '显示') if zh else ('Hide' if checked else 'Show'))

    toggle.toggled.connect(_on_toggle)
    row.addWidget(edit, 1)
    row.addWidget(toggle)
    return box, edit, toggle


def _default_export_filename(selected_categories: Iterable[str]) -> str:
    cats = [c for c in ALL_CATEGORIES if c in set(selected_categories)]
    stamp = datetime.now().strftime('%Y%m%d')
    if len(cats) == 1:
        prefix_map = {
            CATEGORY_MODELS: 'pengtools-models',
            CATEGORY_DATABASES: 'pengtools-databases',
            CATEGORY_SSH_SERVERS: 'pengtools-ssh-servers',
        }
        prefix = prefix_map.get(cats[0], 'pengtools-connections')
    else:
        prefix = 'pengtools-connections'
    return f'{prefix}-{stamp}{BUNDLE_FILE_EXT}'


def format_import_summary(result: ImportResult, *, zh: bool = True) -> str:
    parts: list[str] = []
    for cat in ALL_CATEGORIES:
        st = result.stats.get(cat)
        if st is None:
            continue
        if st.added == st.updated == st.renamed == st.skipped == st.failed == 0:
            continue
        segs: list[str] = []
        if st.added:
            segs.append(f'新增 {st.added}' if zh else f'added {st.added}')
        if st.updated:
            segs.append(f'覆盖 {st.updated}' if zh else f'updated {st.updated}')
        if st.renamed:
            segs.append(f'重命名导入 {st.renamed}' if zh else f'renamed {st.renamed}')
        if st.skipped:
            segs.append(f'跳过 {st.skipped}' if zh else f'skipped {st.skipped}')
        if st.failed:
            segs.append(f'未完成 {st.failed}' if zh else f'failed {st.failed}')
        parts.append(f'{_cat_label(cat, zh)}：' + '、'.join(segs) if zh else f'{_cat_label(cat, zh)}: ' + ', '.join(segs))
    if not parts:
        return '没有写入任何连接变更。' if zh else 'No connection changes were applied.'
    header = (
        '导入完成（脱敏文件不含密码，请按需补填）：'
        if result.mode == MODE_SANITIZED else
        '导入完成（已使用本机加密保存全部凭据）：'
    ) if zh else (
        'Import complete (sanitized bundle has no passwords):'
        if result.mode == MODE_SANITIZED else
        'Import complete (credentials encrypted locally):'
    )
    if result.total_failed:
        header = '部分操作未完成，请核对以下类别。' if zh else 'Some operations did not complete. Check the categories below.'
    lines = [header, *parts]
    if result.warnings:
        lines.append('')
        lines.append('注意事项：' if zh else 'Warnings:')
        lines.extend(f'- {w}' for w in result.warnings[:8])
        if len(result.warnings) > 8:
            lines.append(f'…其余 {len(result.warnings) - 8} 条省略' if zh else f'...and {len(result.warnings) - 8} more')
    return '\n'.join(lines)


# ── 导出弹窗 ───────────────────────────────────────────────────────────────


class ConnectionExportDialog(QDialog):
    """选择要导出的连接及凭据模式（默认脱敏，可选口令加密）。"""

    def __init__(
        self,
        *,
        language: str = 'zh',
        default_categories: Iterable[str] | None = None,
        adapters: StoreAdapters | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.language = 'en' if language == 'en' else 'zh'
        self._zh = self.language == 'zh'
        self._adapters = adapters
        self._default_categories = tuple(
            c for c in (default_categories or ALL_CATEGORIES) if c in ALL_CATEGORIES
        ) or ALL_CATEGORIES
        self.export_summary: dict | None = None
        self._items_by_cat: dict[str, list[PreviewItem]] = list_exportable_connections(
            categories=ALL_CATEGORIES, adapters=adapters,
        )
        self._build_ui()
        self._populate_tree()
        self._sync_state()
        clamp_dialog_geometry(self, 660, 560, min_width=520, min_height=420)

    def _build_ui(self) -> None:
        zh = self._zh
        self.setWindowTitle('导出连接配置' if zh else 'Export connections')
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        subtitle = QLabel(
            '勾选需要导出的模型、数据库或 SSH 服务器连接；默认导出脱敏模板（不含密码/Token），换机迁移可切换口令加密。'
            if zh else
            'Select model, database, or SSH connections to export. Sanitized JSON is selected by default; switch to passphrase encryption for full migration.'
        )
        subtitle.setObjectName('field-hint')
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        sel_row = QHBoxLayout()
        sel_row.setSpacing(6)
        self.select_all_btn = QPushButton('全选' if zh else 'Select all')
        self.select_none_btn = QPushButton('全不选' if zh else 'Clear')
        for b in (self.select_all_btn, self.select_none_btn):
            apply_button(b, 'ghost', compact=True)
            b.setAutoDefault(False)
            sel_row.addWidget(b)
        self.select_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        self.select_none_btn.clicked.connect(lambda: self._set_all_checked(False))
        sel_row.addStretch(1)
        self.count_label = QLabel()
        self.count_label.setObjectName('field-hint')
        sel_row.addWidget(self.count_label)
        root.addLayout(sel_row)

        self.tree = QTreeWidget(self)
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(['连接名称' if zh else 'Connection', '详情' if zh else 'Details'])
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(0, 230)
        self.tree.itemChanged.connect(self._on_tree_item_changed)
        root.addWidget(self.tree, 1)

        mode_group = QGroupBox('凭据处理方式' if zh else 'Credential handling', self)
        mode_layout = QVBoxLayout(mode_group)
        mode_layout.setContentsMargins(12, 10, 12, 10)
        mode_layout.setSpacing(6)

        self._mode_group = QButtonGroup(self)
        self.sanitized_radio = QRadioButton(
            '脱敏导出（默认，推荐发同事）— 移除所有密码、Token、私钥口令与 URI 密码'
            if zh else
            'Sanitized export (default) — strips all passwords, tokens, passphrases, and URI credentials'
        )
        self.encrypted_radio = QRadioButton(
            '口令加密导出（换机迁移）— 使用 AES-256-GCM 加密打包全部连接与密码/Token'
            if zh else
            'Encrypted export (migration) — AES-256-GCM bundle preserving passwords and tokens'
        )
        self.sanitized_radio.setChecked(True)
        self._mode_group.addButton(self.sanitized_radio)
        self._mode_group.addButton(self.encrypted_radio)
        self.sanitized_radio.toggled.connect(self._sync_state)
        self.encrypted_radio.toggled.connect(self._sync_state)
        mode_layout.addWidget(self.sanitized_radio)
        mode_layout.addWidget(self.encrypted_radio)

        self.passphrase_box = QWidget(mode_group)
        pp_layout = QVBoxLayout(self.passphrase_box)
        pp_layout.setContentsMargins(20, 4, 0, 2)
        pp_layout.setSpacing(6)
        row1, self.pass_edit, _ = _make_password_row(
            f'请输入导出口令（至少 {MIN_PASSPHRASE_LENGTH} 位，导入时需输入同一口令）'
            if zh else
            f'Enter export passphrase (min {MIN_PASSPHRASE_LENGTH} chars)',
            zh,
            self.passphrase_box,
        )
        row2, self.pass_confirm_edit, _ = _make_password_row(
            '请再次输入导出口令确认' if zh else 'Confirm export passphrase',
            zh,
            self.passphrase_box,
        )
        self.pass_edit.textChanged.connect(self._sync_state)
        self.pass_confirm_edit.textChanged.connect(self._sync_state)
        self.pass_hint = QLabel(self.passphrase_box)
        self.pass_hint.setObjectName('field-hint')
        self.pass_hint.setWordWrap(True)
        pp_layout.addWidget(row1)
        pp_layout.addWidget(row2)
        pp_layout.addWidget(self.pass_hint)
        mode_layout.addWidget(self.passphrase_box)
        root.addWidget(mode_group)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton('取消' if zh else 'Cancel')
        size_dialog_button(self.cancel_btn, 'secondary')
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self.reject)
        self.export_btn = QPushButton('导出到文件…' if zh else 'Export to file…')
        size_dialog_button(self.export_btn, 'primary')
        self.export_btn.setAutoDefault(False)
        self.export_btn.clicked.connect(self._do_export)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.export_btn)
        root.addLayout(btn_row)

    def _populate_tree(self) -> None:
        zh = self._zh
        self.tree.blockSignals(True)
        self.tree.clear()
        default_set = set(self._default_categories)
        for cat in ALL_CATEGORIES:
            items = self._items_by_cat.get(cat) or []
            parent_item = QTreeWidgetItem(self.tree)
            parent_item.setText(0, f'{_cat_label(cat, zh)} ({len(items)})')
            parent_item.setText(
                1,
                ('暂无已保存连接' if zh else 'No saved connections') if not items else '',
            )
            parent_item.setData(0, _ROLE_CATEGORY, cat)
            if items:
                parent_item.setFlags(
                    parent_item.flags()
                    | Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsAutoTristate
                )
            else:
                parent_item.setFlags(parent_item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                parent_item.setDisabled(True)

            checked_by_default = cat in default_set
            for entry in items:
                child = QTreeWidgetItem(parent_item)
                child.setText(0, entry.name)
                cred_tag = (' · 含凭据' if zh else ' · has credentials') if entry.has_credentials else ''
                child.setText(1, f'{entry.subtitle}{cred_tag}'.strip(' ·'))
                child.setData(0, _ROLE_CATEGORY, cat)
                child.setData(0, _ROLE_ITEM_ID, entry.item_id)
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                child.setCheckState(
                    0,
                    Qt.CheckState.Checked if checked_by_default else Qt.CheckState.Unchecked,
                )
            if items:
                parent_item.setCheckState(
                    0,
                    Qt.CheckState.Checked if checked_by_default else Qt.CheckState.Unchecked,
                )
                parent_item.setExpanded(checked_by_default or len(default_set) == len(ALL_CATEGORIES))
        self.tree.blockSignals(False)

    def _on_tree_item_changed(self, _item: QTreeWidgetItem, _column: int) -> None:
        self._sync_state()

    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            if parent.childCount() == 0:
                continue
            for j in range(parent.childCount()):
                parent.child(j).setCheckState(0, state)
            parent.setCheckState(0, state)
        self.tree.blockSignals(False)
        self._sync_state()

    def selected_ids_by_category(self) -> dict[str, list[str]]:
        selected: dict[str, list[str]] = {}
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            cat = str(parent.data(0, _ROLE_CATEGORY) or '')
            chosen: list[str] = []
            for j in range(parent.childCount()):
                child = parent.child(j)
                if child.checkState(0) == Qt.CheckState.Checked:
                    chosen.append(str(child.data(0, _ROLE_ITEM_ID) or ''))
            if chosen:
                selected[cat] = chosen
        return selected

    def _sync_state(self) -> None:
        zh = self._zh
        selected = self.selected_ids_by_category()
        total_selected = sum(len(v) for v in selected.values())
        total_available = sum(len(v) for v in self._items_by_cat.values())
        self.count_label.setText(
            f'已选 {total_selected} / {total_available} 项'
            if zh else
            f'Selected {total_selected} / {total_available}'
        )
        encrypted = self.encrypted_radio.isChecked()
        self.passphrase_box.setVisible(encrypted)

        pass_ok = True
        if encrypted:
            p1 = self.pass_edit.text()
            p2 = self.pass_confirm_edit.text()
            if len(p1) < MIN_PASSPHRASE_LENGTH:
                pass_ok = False
                self.pass_hint.setText(
                    f'口令长度至少需要 {MIN_PASSPHRASE_LENGTH} 位字符。'
                    if zh else
                    f'Passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters.'
                )
            elif p1 != p2:
                pass_ok = False
                self.pass_hint.setText(
                    '两次输入的口令不一致。' if zh else 'Passphrases do not match.'
                )
            else:
                self.pass_hint.setText(
                    '口令校验通过；请牢记该口令，软件不会保存导出口令。'
                    if zh else
                    'Passphrase ready. Keep it safe; PengTools does not store export passphrases.'
                )

        self.export_btn.setEnabled(total_selected > 0 and pass_ok)

    def _do_export(self) -> None:
        zh = self._zh
        selected = self.selected_ids_by_category()
        if not selected:
            show_warning(self, '导出连接' if zh else 'Export', '请至少勾选一条连接。' if zh else 'Select at least one connection.')
            return
        mode = MODE_ENCRYPTED if self.encrypted_radio.isChecked() else MODE_SANITIZED
        passphrase = self.pass_edit.text() if mode == MODE_ENCRYPTED else ''
        default_dir = os.path.expanduser('~')
        default_path = os.path.join(default_dir, _default_export_filename(selected.keys()))
        file_filter = (
            f'PengTools 连接包 (*{BUNDLE_FILE_EXT});;JSON 文件 (*.json);;所有文件 (*)'
            if zh else
            f'PengTools connection bundle (*{BUNDLE_FILE_EXT});;JSON files (*.json);;All files (*)'
        )
        path, _ = get_save_file_name(
            self,
            '保存连接导出文件' if zh else 'Save connection export',
            default_path,
            file_filter,
            language=self.language,
        )
        if not path:
            return
        if not path.lower().endswith('.json'):
            path = path + BUNDLE_FILE_EXT
        try:
            summary = export_connections_to_file(
                path,
                categories=list(selected.keys()),
                selected_ids=selected,
                mode=mode,
                passphrase=passphrase,
                adapters=self._adapters,
            )
        except ConnectionTransferError as exc:
            show_error(self, '导出失败' if zh else 'Export failed', str(exc))
            return
        except Exception as exc:
            show_error(self, '导出失败' if zh else 'Export failed', str(exc))
            return

        self.export_summary = summary
        counts = summary.get('counts') or {}
        detail_parts = [
            f'{_cat_label(cat, zh)} {counts[cat]} 项' if zh else f'{_cat_label(cat, zh)}: {counts[cat]}'
            for cat in ALL_CATEGORIES
            if counts.get(cat)
        ]
        mode_text = (
            '口令加密迁移包（含加密凭据）' if mode == MODE_ENCRYPTED else '脱敏配置（已移除所有密码与 Token）'
        ) if zh else (
            'Encrypted bundle (credentials encrypted)' if mode == MODE_ENCRYPTED else 'Sanitized bundle (no secrets)'
        )
        msg = (
            f'已导出至：{summary["path"]}\n模式：{mode_text}\n内容：{"、".join(detail_parts)}'
            if zh else
            f'Exported to: {summary["path"]}\nMode: {mode_text}\nContents: {", ".join(detail_parts)}'
        )
        show_info(self, '导出成功' if zh else 'Export complete', msg)
        self.accept()


# ── 导入弹窗 ───────────────────────────────────────────────────────────────


class ConnectionImportDialog(QDialog):
    """预览、解锁（加密包）并按所选策略导入连接。"""

    def __init__(
        self,
        inspection: BundleInspection,
        *,
        language: str = 'zh',
        preferred_categories: Iterable[str] | None = None,
        adapters: StoreAdapters | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.language = 'en' if language == 'en' else 'zh'
        self._zh = self.language == 'zh'
        self._adapters = adapters
        self._preferred_categories = (
            tuple(c for c in preferred_categories if c in ALL_CATEGORIES)
            if preferred_categories else None
        )
        self._inspection = inspection
        self.import_result: ImportResult | None = None
        self._build_ui()
        self._apply_inspection(inspection)
        clamp_dialog_geometry(self, 700, 580, min_width=540, min_height=430)

    def _build_ui(self) -> None:
        zh = self._zh
        self.setWindowTitle('导入连接配置' if zh else 'Import connections')
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        file_row = QHBoxLayout()
        file_row.setSpacing(6)
        self.file_label = QLabel()
        self.file_label.setWordWrap(False)
        self.file_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.pick_file_btn = QPushButton('更换文件…' if zh else 'Choose file…')
        apply_button(self.pick_file_btn, 'secondary', compact=True)
        self.pick_file_btn.setAutoDefault(False)
        self.pick_file_btn.clicked.connect(self._choose_another_file)
        file_row.addWidget(QLabel('导入文件：' if zh else 'File:'), 0)
        file_row.addWidget(self.file_label, 1)
        file_row.addWidget(self.pick_file_btn, 0)
        root.addLayout(file_row)

        self.meta_banner = QLabel()
        self.meta_banner.setObjectName('ops-safety-note')
        self.meta_banner.setWordWrap(True)
        root.addWidget(self.meta_banner)

        # 加密包解锁区
        self.unlock_box = QGroupBox('输入导出口令解锁' if zh else 'Unlock encrypted bundle', self)
        unlock_layout = QVBoxLayout(self.unlock_box)
        unlock_layout.setContentsMargins(12, 10, 12, 10)
        unlock_layout.setSpacing(8)
        unlock_row = QHBoxLayout()
        unlock_row.setSpacing(8)
        pass_row, self.unlock_edit, _ = _make_password_row(
            '请输入导出时设置的口令' if zh else 'Enter export passphrase',
            zh,
            self.unlock_box,
        )
        self.unlock_edit.returnPressed.connect(self._do_unlock)
        self.unlock_edit.textChanged.connect(lambda *_: self.unlock_error.setVisible(False))
        self.unlock_btn = QPushButton('解锁预览' if zh else 'Unlock')
        apply_button(self.unlock_btn, 'primary', compact=True)
        self.unlock_btn.setAutoDefault(False)
        self.unlock_btn.clicked.connect(self._do_unlock)
        unlock_row.addWidget(pass_row, 1)
        unlock_row.addWidget(self.unlock_btn, 0)
        unlock_layout.addLayout(unlock_row)
        self.unlock_error = QLabel()
        self.unlock_error.setWordWrap(True)
        self.unlock_error.setStyleSheet('color: #C62828;')
        self.unlock_error.setVisible(False)
        unlock_layout.addWidget(self.unlock_error)
        root.addWidget(self.unlock_box)

        # 预览区（解锁后展示）
        self.preview_container = QWidget(self)
        pv_layout = QVBoxLayout(self.preview_container)
        pv_layout.setContentsMargins(0, 0, 0, 0)
        pv_layout.setSpacing(8)

        sel_row = QHBoxLayout()
        sel_row.setSpacing(6)
        self.sel_all_btn = QPushButton('全选' if zh else 'Select all')
        self.sel_none_btn = QPushButton('全不选' if zh else 'Clear')
        self.sel_new_btn = QPushButton('仅选新增' if zh else 'New only')
        for b in (self.sel_all_btn, self.sel_none_btn, self.sel_new_btn):
            apply_button(b, 'ghost', compact=True)
            b.setAutoDefault(False)
            sel_row.addWidget(b)
        self.sel_all_btn.clicked.connect(lambda: self._set_selection_mode('all'))
        self.sel_none_btn.clicked.connect(lambda: self._set_selection_mode('none'))
        self.sel_new_btn.clicked.connect(lambda: self._set_selection_mode('new'))
        sel_row.addStretch(1)
        self.preview_count_label = QLabel()
        self.preview_count_label.setObjectName('field-hint')
        sel_row.addWidget(self.preview_count_label)
        pv_layout.addLayout(sel_row)

        self.tree = QTreeWidget(self.preview_container)
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels([
            '连接名称' if zh else 'Connection',
            '详情' if zh else 'Details',
            '状态' if zh else 'Status',
        ])
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setColumnWidth(0, 200)
        self.tree.itemChanged.connect(self._sync_import_button)
        pv_layout.addWidget(self.tree, 1)

        policy_row = QHBoxLayout()
        policy_row.setSpacing(8)
        policy_row.addWidget(QLabel('遇到已存在连接时：' if zh else 'On conflict:'))
        self.policy_combo = QComboBox(self.preview_container)
        self.policy_combo.addItem(
            '跳过已存在（推荐，不改动本地配置）' if zh else 'Skip existing (recommended)',
            CONFLICT_SKIP,
        )
        self.policy_combo.addItem(
            '保留两者（重命名导入为副本）' if zh else 'Keep both (rename imported)',
            CONFLICT_RENAME,
        )
        self.policy_combo.addItem(
            '覆盖已存在（脱敏导入时保留本机已存密码）' if zh else 'Overwrite existing (keeps local secrets for sanitized files)',
            CONFLICT_OVERWRITE,
        )
        policy_row.addWidget(self.policy_combo, 1)
        pv_layout.addLayout(policy_row)

        self.sanitized_note = QLabel(
            '提示：当前为脱敏文件，不包含密码和 Token；导入新增连接后请按需补充密码，覆盖已有连接时会自动保留本机已保存的密码。'
            if zh else
            'Note: Sanitized files omit passwords and tokens. Add credentials after import for new items; overwriting keeps existing local secrets.'
        )
        self.sanitized_note.setObjectName('field-hint')
        self.sanitized_note.setWordWrap(True)
        pv_layout.addWidget(self.sanitized_note)

        root.addWidget(self.preview_container, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton('取消' if zh else 'Cancel')
        size_dialog_button(self.cancel_btn, 'secondary')
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self.reject)
        self.import_btn = QPushButton('导入选中项' if zh else 'Import selected')
        size_dialog_button(self.import_btn, 'primary')
        self.import_btn.setAutoDefault(False)
        self.import_btn.clicked.connect(self._do_import)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.import_btn)
        root.addLayout(btn_row)

    def _apply_inspection(self, inspection: BundleInspection) -> None:
        zh = self._zh
        self._inspection = inspection
        self.file_label.setText(os.path.basename(inspection.source_path))
        self.file_label.setToolTip(inspection.source_path)

        if inspection.source_kind == 'claude_code':
            mode_desc = 'Claude Code 配置文件（自动识别为 Anthropic 模型连接）' if zh else 'Claude Code config (Anthropic model)'
        elif inspection.mode == MODE_ENCRYPTED:
            mode_desc = '口令加密迁移包（AES-256-GCM，含完整凭据）' if zh else 'Encrypted migration bundle (AES-256-GCM, includes credentials)'
        else:
            mode_desc = '脱敏配置包（不含密码与 Token）' if zh else 'Sanitized bundle (no passwords or tokens)'

        count_parts = [
            f'{_cat_label(cat, zh)} {inspection.counts[cat]} 项' if zh else f'{_cat_label(cat, zh)}: {inspection.counts[cat]}'
            for cat in ALL_CATEGORIES
            if inspection.counts.get(cat)
        ]
        meta_lines = [mode_desc]
        if inspection.exported_at:
            meta_lines.append(('导出时间：' if zh else 'Exported: ') + inspection.exported_at)
        if count_parts:
            meta_lines.append(('包含：' if zh else 'Contains: ') + ('、'.join(count_parts) if zh else ', '.join(count_parts)))
        self.meta_banner.setText('  |  '.join(meta_lines))

        self.unlock_box.setVisible(inspection.locked)
        self.preview_container.setVisible(not inspection.locked)
        self.unlock_error.setVisible(False)
        if inspection.locked:
            self.unlock_edit.clear()
            self.unlock_edit.setFocus()
            self.import_btn.setEnabled(False)
            return

        self.sanitized_note.setVisible(
            inspection.mode == MODE_SANITIZED and inspection.source_kind != 'claude_code'
        )
        self._populate_preview_tree()
        self._sync_import_button()

    def _populate_preview_tree(self) -> None:
        zh = self._zh
        self.tree.blockSignals(True)
        self.tree.clear()
        by_cat: dict[str, list[PreviewItem]] = {}
        for item in self._inspection.items:
            by_cat.setdefault(item.category, []).append(item)
        pref = set(self._preferred_categories) if self._preferred_categories else None

        for cat in ALL_CATEGORIES:
            items = by_cat.get(cat)
            if not items:
                continue
            parent_item = QTreeWidgetItem(self.tree)
            parent_item.setText(0, f'{_cat_label(cat, zh)} ({len(items)})')
            parent_item.setData(0, _ROLE_CATEGORY, cat)
            parent_item.setFlags(
                parent_item.flags()
                | Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsAutoTristate
            )
            default_checked = True if pref is None else (cat in pref or not any(c in by_cat for c in pref))
            for entry in items:
                child = QTreeWidgetItem(parent_item)
                child.setText(0, entry.name)
                child.setText(1, entry.subtitle)
                status_parts = [
                    (entry.conflict_reason or ('已存在' if zh else 'Exists'))
                    if entry.conflict else ('新增' if zh else 'New')
                ]
                if entry.has_credentials:
                    status_parts.append('含凭据' if zh else 'with secrets')
                else:
                    status_parts.append('无凭据' if zh else 'no secrets')
                child.setText(2, ' · '.join(status_parts))
                child.setData(0, _ROLE_CATEGORY, cat)
                child.setData(0, _ROLE_ITEM_ID, entry.item_id)
                child.setData(0, _ROLE_CONFLICT, bool(entry.conflict))
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                child.setCheckState(
                    0,
                    Qt.CheckState.Checked if default_checked else Qt.CheckState.Unchecked,
                )
            parent_item.setCheckState(
                0,
                Qt.CheckState.Checked if default_checked else Qt.CheckState.Unchecked,
            )
            parent_item.setExpanded(True)
        self.tree.blockSignals(False)

    def _set_selection_mode(self, mode: str) -> None:
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            checked_cnt = 0
            for j in range(parent.childCount()):
                child = parent.child(j)
                is_conflict = bool(child.data(0, _ROLE_CONFLICT))
                if mode == 'all':
                    want = True
                elif mode == 'new':
                    want = not is_conflict
                else:
                    want = False
                child.setCheckState(0, Qt.CheckState.Checked if want else Qt.CheckState.Unchecked)
                if want:
                    checked_cnt += 1
            if checked_cnt == 0:
                parent.setCheckState(0, Qt.CheckState.Unchecked)
            elif checked_cnt == parent.childCount():
                parent.setCheckState(0, Qt.CheckState.Checked)
            else:
                parent.setCheckState(0, Qt.CheckState.PartiallyChecked)
        self.tree.blockSignals(False)
        self._sync_import_button()

    def selected_ids_by_category(self) -> dict[str, list[str]]:
        selected: dict[str, list[str]] = {}
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            cat = str(parent.data(0, _ROLE_CATEGORY) or '')
            chosen: list[str] = []
            for j in range(parent.childCount()):
                child = parent.child(j)
                if child.checkState(0) == Qt.CheckState.Checked:
                    chosen.append(str(child.data(0, _ROLE_ITEM_ID) or ''))
            if chosen:
                selected[cat] = chosen
        return selected

    def _sync_import_button(self, *_args) -> None:
        zh = self._zh
        if self._inspection.locked:
            self.import_btn.setEnabled(False)
            return
        selected = self.selected_ids_by_category()
        selected_count = sum(len(v) for v in selected.values())
        total = len(self._inspection.items)
        conflicts = sum(1 for item in self._inspection.items if item.conflict)
        if zh:
            suffix = f'（含 {conflicts} 项与本地重名）' if conflicts else ''
            self.preview_count_label.setText(f'已选 {selected_count} / {total} 项{suffix}')
        else:
            suffix = f' ({conflicts} conflict(s))' if conflicts else ''
            self.preview_count_label.setText(f'Selected {selected_count} / {total}{suffix}')
        self.import_btn.setEnabled(selected_count > 0)

    def _do_unlock(self) -> None:
        pwd = self.unlock_edit.text()
        try:
            unlocked = unlock_bundle_inspection(self._inspection, pwd, adapters=self._adapters)
        except ConnectionTransferError as exc:
            self.unlock_error.setText(str(exc))
            self.unlock_error.setVisible(True)
            self.unlock_edit.selectAll()
            self.unlock_edit.setFocus()
            return
        self._apply_inspection(unlocked)

    def _choose_another_file(self) -> None:
        zh = self._zh
        file_filter = (
            f'PengTools 连接包 (*{BUNDLE_FILE_EXT} *.json);;所有文件 (*)'
            if zh else
            f'PengTools connection bundle (*{BUNDLE_FILE_EXT} *.json);;All files (*)'
        )
        start_dir = os.path.dirname(self._inspection.source_path) or os.path.expanduser('~')
        path, _ = get_open_file_name(
            self,
            '选择要导入的连接文件' if zh else 'Choose connection bundle to import',
            start_dir,
            file_filter,
            language=self.language,
        )
        if not path:
            return
        try:
            inspection = inspect_bundle_file(path, adapters=self._adapters)
        except ConnectionTransferError as exc:
            show_warning(self, '无法识别文件' if zh else 'Unrecognized file', str(exc))
            return
        self._apply_inspection(inspection)

    def _do_import(self) -> None:
        zh = self._zh
        selected = self.selected_ids_by_category()
        if not selected:
            return
        policy = str(self.policy_combo.currentData() or CONFLICT_SKIP)
        try:
            result = apply_bundle_import(
                self._inspection,
                selected_ids=selected,
                conflict_policy=policy,
                adapters=self._adapters,
            )
        except ConnectionTransferError as exc:
            show_error(self, '导入失败' if zh else 'Import failed', str(exc))
            return
        except Exception as exc:
            show_error(self, '导入失败' if zh else 'Import failed', str(exc))
            return
        self.import_result = result
        if result.failed_categories and result.changed_categories:
            failed = {cat: selected[cat] for cat in result.failed_categories if cat in selected}
            message = format_import_summary(result, zh=zh)
            if failed and confirm_action(
                self, '仅重试未完成的类别？' if zh else 'Retry incomplete categories only?',
                message + ('\n请确认未完成类别没有写入后再重试。已保存的类别不会重复导入。'
                           if zh else '\nCheck that the incomplete stores did not save. Completed stores will not be replayed.'),
                confirm_text='仅重试未完成项' if zh else 'Retry incomplete', danger=False,
            ):
                retry = apply_bundle_import(self._inspection, selected_ids=failed,
                                            conflict_policy=policy, adapters=self._adapters)
                result.stats.update(retry.stats)
                result.failed_categories = retry.failed_categories
                result.warnings = [warning for stats in result.stats.values() for warning in stats.warnings]
        notify = show_warning if result.total_failed else show_info
        notify(
            self,
            '导入结果' if zh else 'Import summary',
            format_import_summary(result, zh=zh),
        )
        self.accept()


# ── 便捷调用入口 ───────────────────────────────────────────────────────────


def open_export_connections_dialog(
    parent: QWidget | None,
    *,
    language: str = 'zh',
    default_categories: Iterable[str] | None = None,
    adapters: StoreAdapters | None = None,
) -> dict | None:
    """打开导出连接弹窗；成功导出返回摘要字典，取消返回 ``None``。"""
    zh = language != 'en'
    available = list_exportable_connections(categories=ALL_CATEGORIES, adapters=adapters)
    if sum(len(v) for v in available.values()) == 0:
        show_info(
            parent,
            '导出连接' if zh else 'Export connections',
            '当前没有已保存的模型、数据库或 SSH 服务器连接可导出。'
            if zh else
            'There are no saved model, database, or SSH connections to export yet.',
        )
        return None
    dlg = ConnectionExportDialog(
        language=language,
        default_categories=default_categories,
        adapters=adapters,
        parent=parent,
    )
    try:
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return dlg.export_summary
        return None
    finally:
        dlg.deleteLater()


def open_import_connections_dialog(
    parent: QWidget | None,
    *,
    language: str = 'zh',
    preferred_categories: Iterable[str] | None = None,
    file_path: str = '',
    adapters: StoreAdapters | None = None,
) -> ImportResult | None:
    """选择连接包文件并打开预览/解锁/导入弹窗；返回 ``ImportResult`` 或 ``None``。"""
    zh = language != 'en'
    chosen = str(file_path or '').strip()
    if not chosen:
        file_filter = (
            f'PengTools 连接包 (*{BUNDLE_FILE_EXT} *.json);;所有文件 (*)'
            if zh else
            f'PengTools connection bundle (*{BUNDLE_FILE_EXT} *.json);;All files (*)'
        )
        chosen, _ = get_open_file_name(
            parent,
            '选择要导入的连接文件' if zh else 'Choose connection bundle to import',
            os.path.expanduser('~'),
            file_filter,
            language=language,
        )
        if not chosen:
            return None
    try:
        inspection = inspect_bundle_file(chosen, adapters=adapters)
    except ConnectionTransferError as exc:
        show_warning(parent, '无法导入文件' if zh else 'Cannot import file', str(exc))
        return None
    except Exception as exc:
        show_error(parent, '读取导入文件失败' if zh else 'Failed to read file', str(exc))
        return None

    dlg = ConnectionImportDialog(
        inspection,
        language=language,
        preferred_categories=preferred_categories,
        adapters=adapters,
        parent=parent,
    )
    try:
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return dlg.import_result
        return None
    finally:
        dlg.deleteLater()


__all__ = [
    'ConnectionExportDialog',
    'ConnectionImportDialog',
    'format_import_summary',
    'open_export_connections_dialog',
    'open_import_connections_dialog',
]
