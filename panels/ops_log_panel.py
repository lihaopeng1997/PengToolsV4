# -*- coding: utf-8 -*-
"""运维工作台 · 日志排查：开源 SSH 交互终端 + 远端目录 + 批量导出。

技术栈均为开源：Python / Paramiko(SSH) / PyQt6。自研实现，未使用任何商业终端源码或资源。
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from PyQt6.QtCore import QFileInfo, QSize, Qt, QObject, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QIcon, QKeySequence, QShortcut, QTextCursor
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit,
    QProgressBar, QPushButton, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

_PREVIEW_MAX_BYTES = 256 * 1024
_PREVIEW_MAX_LINE_CHARS = 2000
_PREVIEW_MAX_LINES = 2000
_DOWNLOAD_LARGE_WARN_BYTES = 100 * 1024 * 1024


from ui.file_dialog import get_existing_directory, get_open_file_name, get_save_file_name

from tools.ops_ssh import (
    AUTH_KEY, DEFAULT_CATEGORY_NAME, UNCATEGORIZED_ID, OpsConnectionCancelled,
    OpsDownloadCancelled, OpsSshError,
    build_export_jobs, build_remote_grep_command, category_name_map, clone_server_config,
    close_ssh_client, decrypt_secret, delete_category, delete_log_preset, ensure_category,
    exec_remote, extract_logs_parallel, download_remote_file, format_connection_ok,
    format_ssh_command, list_remote_dir, list_remote_log_files,
    load_categories, load_log_settings, safe_download_filename,
    load_server_store, load_servers, make_job_key, open_ssh_client, paramiko_available,
    parent_remote_path, primary_log_path, remote_home_dir, save_log_settings,
    parse_keywords, save_server_store, save_servers, server_auth_method, server_has_credentials,
    server_services, split_extra_keywords, test_connection, upsert_log_preset,
)
from tools.ops_cmd_history import append_command, command_list, load_history, save_history
from ui.button_busy_ring import set_button_busy
from ui.confirm_dialog import confirm_action, offer_next_steps, show_error, show_info, show_success, show_warning
from ui.design_system import apply_button, apply_surface, apply_table
from ui.dialog_buttons import clamp_dialog_geometry
from ui.field_metrics import CompactStepper, apply_form, size_combo, size_line, size_pick_combo
from ui.password_field import PasswordField
from ui.motion import play_dialog_enter
from ui.guided_tour import make_guide_button, start_guided_tour
from ui.page_chrome import make_page_header, make_page_toolbar
from ui.splitter_prefs import install_splitter_prefs
from ui.table_utils import autofit_columns
from ui.ssh_terminal import SshTerminalWidget


class _LinuxQueryWorker(QThread):
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, prompt: str, context: str, cfg, parent=None):
        super().__init__(parent)
        self.prompt = prompt
        self.context = context
        self.cfg = cfg

    def run(self):
        try:
            from tools.ptools_harness import run_task
            self.completed.emit(run_task('linux.query', self.prompt, context=self.context, cfg=self.cfg))
        except Exception as exc:
            self.failed.emit(str(exc))


_ACTIVE_SSH_TEST_WORKERS: set['_SshTestWorker'] = set()


def _stop_dialog_enter_anim(dialog: QDialog) -> None:
    anim = getattr(dialog, '_enter_anim', None)
    if anim is not None:
        try:
            anim.stop()
        except RuntimeError:
            pass


def _style_inline_status(label: QLabel, tone: str) -> None:
    """用 Prism calm 语义色渲染弹窗内联状态条（避免嵌套模态弹窗堆叠）。"""
    try:
        from ui.theme_manager import ThemeManager
        pal = ThemeManager.instance().palette()
    except Exception:
        pal = {}
    if tone == 'ok':
        fg = pal.get('SUCCESS', '#247F75')
        bg = pal.get('SUCCESS_BG', '#E5F4F1')
        bd = pal.get('SUCCESS_BORDER', '#A8D0B6')
    elif tone == 'err':
        fg = pal.get('DANGER', '#C45371')
        bg = pal.get('DANGER_BG', '#FCECEF')
        bd = pal.get('DANGER_BORDER', '#F4C9CE')
    elif tone == 'busy':
        fg = pal.get('ACCENT_INDIGO', '#6C58D9')
        bg = pal.get('SURFACE_SOFT', '#F2EEFB')
        bd = pal.get('BORDER', '#DFD9F0')
    else:
        fg = pal.get('TEXT_MUTED', '#615D73')
        bg = pal.get('SURFACE_SOFT', '#F2EEFB')
        bd = pal.get('BORDER', '#DFD9F0')
    label.setStyleSheet(
        f'QLabel {{ color: {fg}; background: {bg}; border: 1px solid {bd}; '
        f'border-radius: 8px; padding: 6px 10px; font-size: 12px; }}'
    )


class _SshTestWorker(QThread):
    """后台测试 SSH，支持立即取消与独立生命周期（避免关闭弹窗时销毁运行中的 QThread 导致闪退）。"""

    finished_ok = pyqtSignal(dict)
    finished_err = pyqtSignal(str)
    finished_cancelled = pyqtSignal()

    def __init__(self, server: dict, password_override: str | None = None, timeout_sec: int = 15, parent=None):
        super().__init__(parent)
        self._server = dict(server or {})
        self._password = password_override
        self._timeout = int(timeout_sec or 15)
        self._cancel_event = threading.Event()
        self._handles_lock = threading.Lock()
        self._handles: list[object] = []

    def _track_handle(self, handle) -> None:
        if handle is None:
            return
        with self._handles_lock:
            self._handles.append(handle)
        if self._cancel_event.is_set():
            self._close_handle(handle)

    @staticmethod
    def _close_handle(handle) -> None:
        if handle is None:
            return
        try:
            if hasattr(handle, 'get_transport'):
                close_ssh_client(handle)
            elif hasattr(handle, 'close'):
                handle.close()
        except Exception:
            pass

    def request_cancel(self) -> None:
        self._cancel_event.set()
        with self._handles_lock:
            handles = list(self._handles)
        for handle in reversed(handles):
            self._close_handle(handle)

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self):
        try:
            result = test_connection(
                self._server,
                password_override=self._password,
                timeout_sec=self._timeout,
                cancel_event=self._cancel_event,
                on_handle=self._track_handle,
            )
            if self._cancel_event.is_set():
                self.finished_cancelled.emit()
            else:
                self.finished_ok.emit(result if isinstance(result, dict) else {'ok': True})
        except OpsConnectionCancelled:
            self.finished_cancelled.emit()
        except OpsSshError as exc:
            if self._cancel_event.is_set():
                self.finished_cancelled.emit()
            else:
                self.finished_err.emit(str(exc) or 'SSH 连接失败')
        except Exception as exc:
            if self._cancel_event.is_set():
                self.finished_cancelled.emit()
            else:
                self.finished_err.emit(str(exc) or exc.__class__.__name__)
        finally:
            with self._handles_lock:
                self._handles.clear()


def _start_managed_ssh_test(
    server: dict,
    *,
    password_override: str | None = None,
    timeout_sec: int = 15,
    on_ok=None,
    on_err=None,
    on_cancelled=None,
    on_finished=None,
) -> _SshTestWorker:
    """启动独立托管的 SSH 测试线程：parent=None + 模块集合保活 + finished 后 deleteLater()。"""
    worker = _SshTestWorker(
        server,
        password_override=password_override,
        timeout_sec=timeout_sec,
        parent=None,
    )
    _ACTIVE_SSH_TEST_WORKERS.add(worker)

    def _cleanup():
        _ACTIVE_SSH_TEST_WORKERS.discard(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    if on_ok is not None:
        worker.finished_ok.connect(on_ok)
    if on_err is not None:
        worker.finished_err.connect(on_err)
    if on_cancelled is not None:
        worker.finished_cancelled.connect(on_cancelled)
    if on_finished is not None:
        worker.finished.connect(on_finished)
    worker.finished.connect(_cleanup)
    worker.start()
    return worker


def _retire_ssh_test_worker(
    worker: _SshTestWorker | None,
    *,
    cancel: bool = True,
    disconnect_finished=None,
) -> None:
    """安全退场 SSH 测试线程：立即关闭底层 socket 并断开 UI 槽，由 _cleanup 自行释放线程。"""
    if worker is None:
        return
    if cancel:
        try:
            worker.request_cancel()
        except Exception:
            pass
    for sig in (worker.finished_ok, worker.finished_err, worker.finished_cancelled):
        try:
            sig.disconnect()
        except (TypeError, RuntimeError):
            pass
    if disconnect_finished is not None:
        try:
            worker.finished.disconnect(disconnect_finished)
        except (TypeError, RuntimeError):
            pass




class _ExportBridge(QObject):
    result_ready = pyqtSignal(int, dict)
    finished = pyqtSignal(int, list)
    failed = pyqtSignal(int, str)
    progress_updated = pyqtSignal(int, dict)
    download_progress = pyqtSignal(int, object, object)
    download_finished = pyqtSignal(int, dict)
    download_failed = pyqtSignal(int, str, bool)


class _Worker(QThread):
    ok = pyqtSignal(object)
    fail = pyqtSignal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.ok.emit(self._fn())
        except OpsSshError as exc:
            self.fail.emit(str(exc))
        except Exception as exc:
            self.fail.emit(str(exc) or exc.__class__.__name__)


class CategoryManageDialog(QDialog):
    """用户自定义服务器分类：新增 / 重命名 / 删除（删除后机器归入未分类）。"""

    def __init__(self, language='zh', categories=None, servers=None, parent=None):
        super().__init__(parent)
        self.language = language
        self._categories = [dict(c) for c in (categories or [])]
        self._servers = [dict(s) for s in (servers or [])]
        zh = language == 'zh'
        self.setWindowTitle('管理服务器分类' if zh else 'Manage server categories')
        clamp_dialog_geometry(self, 440, 420, min_width=440, min_height=320)
        layout = QVBoxLayout(self)
        hint = QLabel(
            '自定义分类，例如：集成服务器、模拟服务器、生产服务器。删除分类后，其下服务器会回到「未分类」。'
            if zh else
            'Define categories like Integration / Simulation / Production. Deleting moves hosts to Uncategorized.'
        )
        hint.setObjectName('field-hint')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.list = QListWidget()
        self.list.setProperty('prismDialogList', True)
        layout.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.add_btn = QPushButton('新增分类' if zh else 'Add')
        self.rename_btn = QPushButton('重命名' if zh else 'Rename')
        self.del_btn = QPushButton('删除' if zh else 'Delete')
        self.add_btn.clicked.connect(self._add)
        self.rename_btn.clicked.connect(self._rename)
        self.del_btn.clicked.connect(self._delete)
        for b in (self.add_btn, self.rename_btn, self.del_btn):
            row.addWidget(b)
        row.addStretch(1)
        layout.addLayout(row)
        buttons = QDialogButtonBox()
        buttons.addButton('确定' if zh else 'OK', QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton('取消' if zh else 'Cancel', QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._reload()

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def _reload(self):
        self.list.clear()
        cats = sorted(self._categories, key=lambda c: (int(c.get('sort') or 0), c.get('name') or ''))
        counts = {}
        for s in self._servers:
            cid = s.get('category_id') or UNCATEGORIZED_ID
            counts[cid] = counts.get(cid, 0) + 1
        for cat in cats:
            n = counts.get(cat.get('id'), 0)
            label = f"{cat.get('name')}  ·  {n} 台"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, cat.get('id'))
            if cat.get('id') == UNCATEGORIZED_ID:
                item.setToolTip('系统内置，不可删除' if self.language == 'zh' else 'Built-in, cannot delete')
            self.list.addItem(item)

    def _add(self):
        zh = self.language == 'zh'
        dlg = QInputDialog(self)
        dlg.setWindowTitle('新增分类' if zh else 'Add')
        dlg.setLabelText('分类名称' if zh else 'Name')
        dlg.setOkButtonText('确定' if zh else 'OK')
        dlg.setCancelButtonText('取消' if zh else 'Cancel')
        try:
            if not dlg.exec():
                return
            name = (dlg.textValue() or '').strip()
        finally:
            dlg.deleteLater()
        if not name:
            return
        self._categories, _cid = ensure_category(self._categories, name)
        self._reload()

    def _rename(self):
        item = self.list.currentItem()
        if not item:
            return
        cid = item.data(Qt.ItemDataRole.UserRole)
        cat = next((c for c in self._categories if c.get('id') == cid), None)
        if not cat:
            return
        zh = self.language == 'zh'
        if cid == UNCATEGORIZED_ID:
            show_warning(self, 'PengTools', '「未分类」不可重命名' if zh else 'Cannot rename Uncategorized')
            return
        dlg = QInputDialog(self)
        dlg.setWindowTitle('重命名分类' if zh else 'Rename')
        dlg.setLabelText('分类名称' if zh else 'Name')
        dlg.setTextValue(cat.get('name') or '')
        dlg.setOkButtonText('确定' if zh else 'OK')
        dlg.setCancelButtonText('取消' if zh else 'Cancel')
        try:
            if not dlg.exec():
                return
            name = (dlg.textValue() or '').strip()
        finally:
            dlg.deleteLater()
        if not name:
            return
        for c in self._categories:
            if c.get('id') != cid and c.get('name') == name:
                show_warning(self, 'PengTools', '分类名已存在' if zh else 'Name already exists')
                return
        cat['name'] = name
        for s in self._servers:
            if s.get('category_id') == cid:
                s['group'] = name
        self._reload()

    def done(self, result):
        _stop_dialog_enter_anim(self)
        super().done(result)

    def _delete(self):
        item = self.list.currentItem()
        if not item:
            return
        cid = item.data(Qt.ItemDataRole.UserRole)
        zh = self.language == 'zh'
        if cid == UNCATEGORIZED_ID:
            show_warning(self, 'PengTools', '「未分类」不可删除' if zh else 'Cannot delete Uncategorized')
            return
        cat = next((c for c in self._categories if c.get('id') == cid), None)
        n = sum(1 for s in self._servers if s.get('category_id') == cid)
        msg = (
            f'确定删除分类「{cat.get("name") if cat else cid}」吗？\n其下 {n} 台服务器将归入「未分类」。'
            if zh else
            f'Delete category? {n} server(s) move to Uncategorized.'
        )
        if not confirm_action(self, '删除分类' if zh else 'Delete', msg, confirm_text='删除' if zh else 'Delete', danger=True):
            return
        self._categories, self._servers = delete_category(self._categories, self._servers, cid)
        self._reload()

    def result_data(self) -> tuple[list[dict], list[dict]]:
        return list(self._categories), list(self._servers)


class ServerEditorDialog(QDialog):
    def __init__(self, language='zh', server=None, categories=None, parent=None, *, mode: str = 'auto'):
        super().__init__(parent)
        self.language = language
        self._server = dict(server or {})
        self._categories = [dict(c) for c in (categories or load_categories())]
        self._mode = mode if mode in ('add', 'edit', 'clone') else ('edit' if self._server.get('id') else 'add')
        self._test_worker: _SshTestWorker | None = None
        self._test_finished_cb = None
        self._test_gen = 0
        self._closing = False
        zh = language == 'zh'
        self.setObjectName('server-editor-dialog')
        if self._mode == 'clone':
            win_title = '复制并新增服务器' if zh else 'Clone server'
        elif self._mode == 'edit':
            win_title = '编辑服务器' if zh else 'Edit server'
        else:
            win_title = '新增服务器' if zh else 'Add server'
        self.setWindowTitle(win_title)
        clamp_dialog_geometry(self, 740, 610, min_width=640, min_height=500)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        title = QLabel(self.windowTitle())
        title.setObjectName('dialog-title')
        layout.addWidget(title)
        form = QFormLayout()
        apply_form(form)
        self.name_edit = QLineEdit(self._server.get('name', ''))
        size_line(self.name_edit, 'std')
        self.host_edit = QLineEdit(self._server.get('host', ''))
        size_line(self.host_edit, 'std')
        self.port_spin = CompactStepper(1, 65535, int(self._server.get('port') or 22), edit_width=64)
        self.user_edit = QLineEdit(self._server.get('username', ''))
        size_line(self.user_edit, 'std')
        self.password_field = PasswordField(language, self._server.get('password_token'))
        self.password_edit = self.password_field.edit
        pwd_wrap = self.password_field
        # 登录方式：密码 / 密钥（服务器禁用密码登录时必须用密钥）
        self.auth_combo = QComboBox()
        self.auth_combo.addItem('密码' if zh else 'Password', 'password')
        self.auth_combo.addItem('密钥（私钥文件 / 本机 ~/.ssh）' if zh else 'Key (file or ~/.ssh)', 'key')
        size_combo(self.auth_combo)
        self.auth_combo.setCurrentIndex(max(0, self.auth_combo.findData(
            'key' if str(self._server.get('auth_method') or '') == 'key' else 'password')))
        self.key_path_edit = QLineEdit(str(self._server.get('key_path') or ''))
        size_line(self.key_path_edit, 'std')
        self.key_path_edit.setPlaceholderText(
            '留空 = 使用本机 ~/.ssh 默认密钥与 ssh-agent' if zh else 'Empty = default ~/.ssh keys and ssh-agent'
        )
        key_browse = QPushButton()
        apply_button(key_browse, 'ghost', compact=True, icon='folder-open', icon_size=16)
        key_browse.clicked.connect(self._browse_key_file)
        key_row = QHBoxLayout()
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.addWidget(self.key_path_edit, 1)
        key_row.addWidget(key_browse)
        self.key_wrap = QWidget()
        self.key_wrap.setLayout(key_row)
        self.key_passphrase_field = PasswordField(language, self._server.get('key_passphrase_token'))
        self.save_password_check = QCheckBox('保存密码到本机' if zh else 'Save password locally')
        self.save_password_check.setChecked(True)
        self.save_password_check.setToolTip(
            '勾选后密码加密写入 data（Windows 优先 DPAPI）；取消则本次可用但不落盘'
            if zh else
            'Encrypt to local data/ when checked; uncheck to use once without saving'
        )
        # 多服务日志路径表
        svc_box = QVBoxLayout()
        svc_box.setSpacing(4)
        self.services_table = QTableWidget(0, 3)
        self.services_table.setHorizontalHeaderLabels(
            ['服务名', '日志路径', '启用'] if zh else ['Service', 'Log path', 'On']
        )
        try:
            from ui.design_system import apply_list_header
            apply_list_header(self.services_table.horizontalHeader())
        except Exception:
            pass
        self.services_table.setMinimumHeight(180)
        self.services_table.setMaximumHeight(280)
        autofit_columns(self.services_table).configure({0: 120, 1: 360}, minimum=True)
        self.services_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.services_table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.services_table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        svc_btns = QHBoxLayout()
        self.add_svc_btn = QPushButton('添加服务' if zh else 'Add service')
        apply_button(self.add_svc_btn, 'ghost', compact=True)
        self.add_svc_btn.clicked.connect(self._add_service_row)
        self.del_svc_btn = QPushButton('删除' if zh else 'Remove')
        apply_button(self.del_svc_btn, 'ghost', compact=True)
        self.del_svc_btn.clicked.connect(self._del_service_row)
        svc_btns.addWidget(self.add_svc_btn)
        svc_btns.addWidget(self.del_svc_btn)
        svc_btns.addStretch(1)
        svc_box.addWidget(self.services_table)
        svc_box.addLayout(svc_btns)
        svc_wrap = QWidget()
        svc_wrap.setLayout(svc_box)
        self._load_services_table()
        # 分类：下拉选择 + 可手写新分类名
        cat_row = QHBoxLayout()
        self.category_combo = QComboBox()
        self.category_combo.setEditable(True)
        size_combo(self.category_combo, 'md')
        self._fill_category_combo()
        current_cid = self._server.get('category_id') or UNCATEGORIZED_ID
        idx = self.category_combo.findData(current_cid)
        if idx >= 0:
            self.category_combo.setCurrentIndex(idx)
        elif self._server.get('group'):
            self.category_combo.setEditText(str(self._server.get('group')))
        self.new_cat_btn = QPushButton('新建' if zh else 'New')
        apply_button(self.new_cat_btn, 'ghost', compact=True)
        self.new_cat_btn.clicked.connect(self._quick_new_category)
        cat_row.addWidget(self.category_combo, 1)
        cat_row.addWidget(self.new_cat_btn)
        cat_wrap = QWidget()
        cat_wrap.setLayout(cat_row)
        form.addRow('名称' if zh else 'Name', self.name_edit)
        form.addRow('主机' if zh else 'Host', self.host_edit)
        form.addRow('端口' if zh else 'Port', self.port_spin)
        form.addRow('用户名' if zh else 'Username', self.user_edit)
        form.addRow('登录方式' if zh else 'Sign-in', self.auth_combo)
        form.addRow('密码' if zh else 'Password', pwd_wrap)
        form.addRow('', self.save_password_check)
        form.addRow('私钥文件' if zh else 'Private key', self.key_wrap)
        form.addRow('私钥口令' if zh else 'Passphrase', self.key_passphrase_field)
        self._auth_form = form
        self._auth_rows = {'password': (pwd_wrap, self.save_password_check),
                           'key': (self.key_wrap, self.key_passphrase_field)}
        self.auth_combo.currentIndexChanged.connect(self._sync_auth_rows)
        self._sync_auth_rows()
        form.addRow('服务与日志' if zh else 'Services / logs', svc_wrap)
        form.addRow('分类' if zh else 'Category', cat_wrap)
        layout.addLayout(form)
        if self._mode == 'clone':
            hint_text = (
                '已复用原服务器的连接、分类、服务日志路径与已保存凭据；修改主机或名称后即可直接测试并保存。'
                if zh else
                'Cloned host settings, category, services, and saved credentials; update host/name and save.'
            )
        else:
            hint_text = (
                '一台机可配多个服务路径。密码可粘贴并加密保存。导出时可多机多路径并行截取。'
                if zh else
                'Multiple service log paths per host. Password paste + encrypted save. Batch multi-path export.'
            )
        hint = QLabel(hint_text)
        hint.setObjectName('field-hint')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.test_status_label = QLabel('')
        self.test_status_label.setWordWrap(True)
        self.test_status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.test_status_label.setVisible(False)
        layout.addWidget(self.test_status_label)
        # 不用 StandardButton 文案（系统可能显示英文 Save/Cancel）
        buttons = QDialogButtonBox()
        self.save_btn = buttons.addButton(
            '保存' if zh else 'Save', QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.cancel_btn = buttons.addButton(
            '取消' if zh else 'Cancel', QDialogButtonBox.ButtonRole.RejectRole,
        )
        self.test_btn = buttons.addButton(
            '测试连接' if zh else 'Test', QDialogButtonBox.ButtonRole.ActionRole,
        )
        self.test_btn.clicked.connect(self._test)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        if self._mode == 'clone':
            QTimer.singleShot(0, self._focus_clone_target)

    def _focus_clone_target(self):
        if self._closing:
            return
        target = self.host_edit if self.host_edit.text().strip() else self.name_edit
        target.setFocus()
        target.selectAll()

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def done(self, result):
        self._closing = True
        self._cancel_test(silent=True)
        _stop_dialog_enter_anim(self)
        super().done(result)

    def closeEvent(self, event):
        self._closing = True
        self._cancel_test(silent=True)
        _stop_dialog_enter_anim(self)
        super().closeEvent(event)

    def _load_services_table(self):
        from tools.ops_ssh import server_services
        services = server_services(self._server, only_enabled=False)
        self.services_table.setRowCount(0)
        if not services:
            self._add_service_row(name='默认服务', path=str(self._server.get('default_log_path') or ''))
            return
        for svc in services:
            self._add_service_row(
                name=str(svc.get('name') or ''),
                path=str(svc.get('log_path') or ''),
                enabled=bool(svc.get('enabled', True)),
                sid=str(svc.get('id') or ''),
            )

    def _add_service_row(self, name='', path='', enabled=True, sid=''):
        import uuid
        row = self.services_table.rowCount()
        self.services_table.insertRow(row)
        name_item = QTableWidgetItem(name or f'服务{row + 1}')
        path_item = QTableWidgetItem(path or '')
        en_item = QTableWidgetItem()
        en_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        en_item.setCheckState(Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)
        if not sid:
            sid = uuid.uuid4().hex[:10]
        name_item.setData(Qt.ItemDataRole.UserRole, sid)
        self.services_table.setItem(row, 0, name_item)
        self.services_table.setItem(row, 1, path_item)
        self.services_table.setItem(row, 2, en_item)

    def _del_service_row(self):
        row = self.services_table.currentRow()
        if row >= 0:
            self.services_table.removeRow(row)

    def _collect_services(self) -> list[dict]:
        out = []
        for row in range(self.services_table.rowCount()):
            name_item = self.services_table.item(row, 0)
            path_item = self.services_table.item(row, 1)
            en_item = self.services_table.item(row, 2)
            name = (name_item.text() if name_item else '').strip()
            path = (path_item.text() if path_item else '').strip()
            if not name and not path:
                continue
            sid = ''
            if name_item:
                sid = str(name_item.data(Qt.ItemDataRole.UserRole) or '')
            enabled = True
            if en_item is not None:
                enabled = en_item.checkState() == Qt.CheckState.Checked
            out.append({
                'id': sid or __import__('uuid').uuid4().hex[:10],
                'name': name or f'服务{row + 1}',
                'log_path': path,
                'enabled': enabled,
            })
        return out

    def _fill_category_combo(self):
        self.category_combo.blockSignals(True)
        self.category_combo.clear()
        for cat in sorted(self._categories, key=lambda c: (int(c.get('sort') or 0), c.get('name') or '')):
            self.category_combo.addItem(cat.get('name') or DEFAULT_CATEGORY_NAME, cat.get('id'))
        self.category_combo.blockSignals(False)

    def _quick_new_category(self):
        zh = self.language == 'zh'
        dlg = QInputDialog(self)
        dlg.setWindowTitle('新建分类' if zh else 'New category')
        dlg.setLabelText('分类名称，例如：集成服务器' if zh else 'Name')
        dlg.setOkButtonText('确定' if zh else 'OK')
        dlg.setCancelButtonText('取消' if zh else 'Cancel')
        try:
            if not dlg.exec():
                return
            name = (dlg.textValue() or '').strip()
        finally:
            dlg.deleteLater()
        if not name:
            return
        self._categories, cid = ensure_category(self._categories, name)
        self._fill_category_combo()
        idx = self.category_combo.findData(cid)
        if idx >= 0:
            self.category_combo.setCurrentIndex(idx)
        else:
            self.category_combo.setEditText(name)

    def categories(self) -> list[dict]:
        return list(self._categories)

    def _uses_key(self) -> bool:
        return self.auth_combo.currentData() == 'key'

    def _sync_auth_rows(self, *_args):
        method = 'key' if self._uses_key() else 'password'
        for name, widgets in self._auth_rows.items():
            for widget in widgets:
                self._auth_form.setRowVisible(widget, name == method)

    def _browse_key_file(self):
        start = os.path.expanduser('~/.ssh')
        path, _filter = get_open_file_name(
            self,
            '选择私钥文件' if self.language == 'zh' else 'Choose private key',
            start if os.path.isdir(start) else os.path.expanduser('~'),
            '所有文件 (*.*)' if self.language == 'zh' else 'All files (*)',
            language=self.language,
        )
        if path:
            self.key_path_edit.setText(path)

    def _password_for_use(self) -> str:
        from tools.ops_ssh import _clean_password
        text = self.password_edit.text()
        if not text and self.password_field.action() == 'keep':
            text = decrypt_secret(self.password_field.stored)
        return _clean_password(text)

    def _set_test_status(self, text: str, tone: str = 'info'):
        if self._closing:
            return
        msg = str(text or '').strip()
        if not msg:
            self.test_status_label.setVisible(False)
            self.test_status_label.setText('')
            return
        _style_inline_status(self.test_status_label, tone)
        self.test_status_label.setText(msg)
        self.test_status_label.setVisible(True)

    def _has_kept_password_token(self) -> bool:
        return bool(self.password_field.stored) and self.password_field.action() == 'keep'

    def _cancel_test(self, *, silent: bool = False):
        self._test_gen += 1
        worker = self._test_worker
        fin_cb = self._test_finished_cb
        self._test_worker = None
        self._test_finished_cb = None
        if worker is not None:
            _retire_ssh_test_worker(worker, cancel=True, disconnect_finished=fin_cb)
        self._restore_test_btn()
        if not silent and not self._closing:
            zh = self.language == 'zh'
            self._set_test_status('已取消连接测试' if zh else 'Connection test cancelled', 'info')

    def _test(self):
        zh = self.language == 'zh'
        if self._test_worker is not None and self._test_worker.isRunning():
            self._cancel_test(silent=False)
            return
        if not self.host_edit.text().strip() or not self.user_edit.text().strip():
            self._set_test_status('请先填写主机和用户名' if zh else 'Host and username required', 'err')
            return
        if not paramiko_available():
            self._set_test_status('未安装 paramiko，无法测试 SSH' if zh else 'paramiko missing', 'err')
            return
        pwd = '' if self._uses_key() else self._password_for_use()
        if not self._uses_key() and not pwd and not self._has_kept_password_token():
            self._set_test_status(
                '请先输入或粘贴密码（或使用已保存密码）' if zh else 'Password required',
                'err',
            )
            return
        self._test_gen += 1
        gen = self._test_gen
        draft = self._draft_server(for_persist=False)
        self.test_btn.setText('取消测试' if zh else 'Cancel test')
        set_button_busy(self.test_btn, True)
        host = draft.get('host') or ''
        port = draft.get('port') or 22
        self._set_test_status(
            f'正在测试连接 {draft.get("username")}@{host}:{port}…（再次点击「取消测试」可立即中止）'
            if zh else
            f'Testing {draft.get("username")}@{host}:{port}… (click again to cancel)',
            'busy',
        )

        def _on_ok(result: dict):
            if gen != self._test_gen or self._closing:
                return
            self._set_test_status('✓ ' + format_connection_ok(result, self.language), 'ok')

        def _on_err(message: str):
            if gen != self._test_gen or self._closing:
                return
            self._set_test_status(
                '✗ ' + (message or ('连接失败' if zh else 'Connection failed')),
                'err',
            )

        def _on_cancelled():
            if gen != self._test_gen or self._closing:
                return
            self._set_test_status('已取消连接测试' if zh else 'Connection test cancelled', 'info')

        def _on_finished():
            if gen != self._test_gen:
                return
            self._test_worker = None
            self._test_finished_cb = None
            if not self._closing:
                self._restore_test_btn()

        self._test_finished_cb = _on_finished
        self._test_worker = _start_managed_ssh_test(
            draft,
            password_override=None if self._uses_key() else (pwd or None),
            timeout_sec=15,
            on_ok=_on_ok,
            on_err=_on_err,
            on_cancelled=_on_cancelled,
            on_finished=_on_finished,
        )

    def _restore_test_btn(self):
        try:
            zh = self.language == 'zh'
            self.test_btn.setEnabled(True)
            self.test_btn.setText('测试连接' if zh else 'Test')
            set_button_busy(self.test_btn, False)
        except RuntimeError:
            pass

    def _draft_server(self, *, for_persist: bool = True) -> dict:
        data = dict(self._server)
        # 分类：优先 combo data；手写新名称则 ensure_category
        cid = self.category_combo.currentData()
        typed_name = self.category_combo.currentText().strip()
        if cid and self.category_combo.findData(cid) == self.category_combo.currentIndex():
            cat = next((c for c in self._categories if c.get('id') == cid), None)
            gname = (cat.get('name') if cat else typed_name) or ''
            if cat and cat.get('id') == UNCATEGORIZED_ID:
                gname = ''
        else:
            self._categories, cid = ensure_category(self._categories, typed_name)
            gname = typed_name if typed_name and typed_name != DEFAULT_CATEGORY_NAME else ''
        services = self._collect_services()
        default_path = ''
        for svc in services:
            if svc.get('enabled', True) and str(svc.get('log_path') or '').strip():
                default_path = str(svc['log_path']).strip()
                break
        if not default_path and services:
            default_path = str(services[0].get('log_path') or '').strip()
        data.update({
            'name': self.name_edit.text().strip() or self.host_edit.text().strip(),
            'host': self.host_edit.text().strip(),
            'port': self.port_spin.value(),
            'username': self.user_edit.text().strip(),
            'default_log_path': default_path,
            'services': services,
            'category_id': cid or UNCATEGORIZED_ID,
            'group': gname,
            'enabled': True,
            'auth_method': 'key' if self._uses_key() else 'password',
            'key_path': self.key_path_edit.text().strip(),
        })
        for field, name in (
            (self.key_passphrase_field, 'key_passphrase'),
            (self.password_field, 'password'),
        ):
            action = field.action()
            token_key = name + '_token'
            data.pop(name, None)
            if action == 'replace':
                value = self._password_for_use() if name == 'password' else field.edit.text()
                if value:
                    data[name] = value
                    data.pop(token_key, None)
                else:
                    data[token_key] = ''
            elif action == 'clear':
                data[token_key] = ''
        if for_persist and not self.save_password_check.isChecked() and not self._uses_key():
            data['password_token'] = ''
            if data.get('password'):
                data['_skip_persist_password'] = True
        return data

    def _accept(self):
        zh = self.language == 'zh'
        if not self.host_edit.text().strip() or not self.user_edit.text().strip():
            show_warning(self, 'PengTools', '请填写主机和用户名' if zh else 'Host and username required')
            return
        if (
            not self._uses_key()
            and not self._server.get('id')
            and not self._password_for_use()
            and not self._has_kept_password_token()
        ):
            show_warning(
                self, 'PengTools',
                '请输入或粘贴密码' if zh else 'Enter or paste a password',
            )
            return
        key_path = os.path.expandvars(os.path.expanduser(self.key_path_edit.text().strip()))
        if self._uses_key() and key_path and not os.path.isfile(key_path):
            show_warning(self, 'PengTools', '找不到私钥文件，请重新选择' if zh else 'Private key file not found')
            return
        self._cancel_test(silent=True)
        self.accept()

    def server_data(self) -> dict:
        return self._draft_server(for_persist=True)



class LogSettingsDialog(QDialog):
    """截取/导出可配置项（不占左侧主操作区）。"""

    def __init__(self, language: str = 'zh', parent=None):
        super().__init__(parent)
        self.language = language
        zh = language == 'zh'
        self.setObjectName('log-settings-dialog')
        self.setWindowTitle('截取设置' if zh else 'Capture settings')
        clamp_dialog_geometry(self, 560, 420, min_width=440, min_height=360)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        apply_form(form)
        s = load_log_settings()
        self.context_spin = CompactStepper(0, 200, int(s.get('context_lines') or 20))
        self.tail_spin = CompactStepper(20, 5000, int(s.get('tail_lines') or 100), edit_width=64)
        self.workers_spin = CompactStepper(1, 16, int(s.get('max_workers') or 4))
        self.timeout_spin = CompactStepper(5, 600, int(s.get('timeout_sec') or 60))
        self.timeout_spin.setToolTip(
            '单次截取基础读取超时（秒）；超过 100MB 的大日志会自动按文件大小放宽等待时长'
            if zh else
            'Base read timeout (s); files over 100MB automatically extend scan timeout'
        )
        self.case_check = QCheckBox('忽略大小写' if zh else 'Ignore case')
        self.case_check.setChecked(bool(s.get('case_insensitive', True)))
        self.remote_check = QCheckBox('默认展开远端目录' if zh else 'Show remote browser by default')
        self.remote_check.setChecked(bool(s.get('show_remote_browser', False)))
        form.addRow('上下文行数' if zh else 'Context lines', self.context_spin)
        form.addRow('看尾部行数' if zh else 'Tail lines', self.tail_spin)
        form.addRow('并行数' if zh else 'Parallel', self.workers_spin)
        form.addRow('超时(秒)' if zh else 'Timeout (s)', self.timeout_spin)
        form.addRow(self.case_check)
        form.addRow(self.remote_check)
        layout.addLayout(form)
        note = QLabel(
            '这些选项会保存到本机 data，下次打开仍有效。日常截取左侧只填关键字与路径。'
            if zh else
            'Saved to local data/. Left panel only needs path and keywords day-to-day.'
        )
        note.setObjectName('field-hint')
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox()
        buttons.addButton('确定' if zh else 'OK', QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton('取消' if zh else 'Cancel', QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def values(self) -> dict:
        return {
            'context_lines': self.context_spin.value(),
            'tail_lines': self.tail_spin.value(),
            'max_workers': self.workers_spin.value(),
            'timeout_sec': self.timeout_spin.value(),
            'case_insensitive': self.case_check.isChecked(),
            'show_remote_browser': self.remote_check.isChecked(),
        }



class ServerManageDialog(QDialog):
    """管理服务器：支持搜索筛选、复制连接/快速克隆、安全复制 SSH 命令与可取消连通测试。"""

    def __init__(self, language='zh', servers=None, categories=None, parent=None):
        super().__init__(parent)
        self.language = language
        self._servers = [dict(s) for s in (servers or [])]
        self._categories = [dict(c) for c in (categories or load_categories())]
        self._changed = False
        self._closing = False
        self._test_worker: _SshTestWorker | None = None
        self._test_finished_cb = None
        self._test_gen = 0
        self._testing_server_id: str | None = None
        self._test_states: dict[str, dict] = {}
        zh = language == 'zh'
        self.setObjectName('server-manage-dialog')
        self.setWindowTitle('管理服务器' if zh else 'Manage servers')
        clamp_dialog_geometry(self, 920, 620, min_width=700, min_height=500)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)
        title = QLabel('管理服务器' if zh else 'Manage servers')
        title.setObjectName('dialog-title')
        header_row.addWidget(title)
        self.count_label = QLabel('')
        self.count_label.setObjectName('status-pill')
        header_row.addWidget(self.count_label)
        header_row.addStretch(1)
        root.addLayout(header_row)

        hint = QLabel(
            '支持按分类/关键词筛选、复制连接快速新增同网段节点、右键复制安全 SSH 命令（不含密码），以及可随时取消的连通测试。'
            if zh else
            'Filter by category/keyword, clone existing connections, copy safe SSH commands (no passwords), and run cancelable connectivity tests.'
        )
        hint.setObjectName('field-hint')
        hint.setWordWrap(True)
        root.addWidget(hint)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.category_filter = QComboBox()
        size_combo(self.category_filter, 'md')
        self.category_filter.currentIndexChanged.connect(lambda *_: self._reload())
        filter_row.addWidget(QLabel('分类:' if zh else 'Category:'))
        filter_row.addWidget(self.category_filter)
        self.search_edit = QLineEdit()
        size_line(self.search_edit, 'std')
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setPlaceholderText(
            '搜索名称 / 主机 / 用户名 / 服务路径…' if zh else 'Search name / host / user / service…'
        )
        self.search_edit.textChanged.connect(lambda *_: self._reload())
        filter_row.addWidget(self.search_edit, 1)
        self.manage_cat_btn = QPushButton('分类管理…' if zh else 'Categories…')
        apply_button(self.manage_cat_btn, 'secondary', compact=True)
        self.manage_cat_btn.setToolTip('新增、重命名或删除服务器分类' if zh else 'Add, rename or delete categories')
        self.manage_cat_btn.clicked.connect(self._manage_categories)
        filter_row.addWidget(self.manage_cat_btn)
        root.addLayout(filter_row)

        self.list = QListWidget()
        self.list.setObjectName('ops-command-list')
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._show_item_menu)
        self.list.itemDoubleClicked.connect(lambda *_: self._edit())
        self.list.currentItemChanged.connect(lambda *_: self._sync_action_buttons())
        root.addWidget(self.list, 1)

        self.status_label = QLabel('')
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_label.setVisible(False)
        root.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.add_btn = QPushButton('新增' if zh else 'Add')
        apply_button(self.add_btn, 'secondary', compact=True, icon='server-add', icon_size=16)
        self.add_btn.clicked.connect(self._add)
        self.clone_btn = QPushButton('复制连接' if zh else 'Clone')
        apply_button(self.clone_btn, 'secondary', compact=True, icon='copy', icon_size=15)
        self.clone_btn.setToolTip(
            '基于当前服务器配置复制新增（保留分类、服务路径与已保存凭据） · Ctrl+D'
            if zh else
            'Clone selected connection (preserves category, services & saved credentials) · Ctrl+D'
        )
        self.clone_btn.clicked.connect(lambda: self._clone(quick=False))
        self.edit_btn = QPushButton('编辑' if zh else 'Edit')
        apply_button(self.edit_btn, 'secondary', compact=True, icon='edit', icon_size=16)
        self.edit_btn.clicked.connect(self._edit)
        self.copy_ssh_btn = QPushButton('复制命令' if zh else 'Copy SSH')
        apply_button(self.copy_ssh_btn, 'ghost', compact=True, icon='terminal', icon_size=15)
        self.copy_ssh_btn.setToolTip(
            '复制 ssh 连接命令到剪贴板（绝不包含密码）' if zh else 'Copy ssh command to clipboard (no password)'
        )
        self.copy_ssh_btn.clicked.connect(self._copy_ssh_command)
        self.test_btn = QPushButton('测试连接' if zh else 'Test')
        apply_button(self.test_btn, 'ghost', compact=True)
        self.test_btn.clicked.connect(self._test)
        self.del_btn = QPushButton('删除' if zh else 'Delete')
        apply_button(self.del_btn, 'danger', compact=True, icon='delete', icon_size=16)
        self.del_btn.clicked.connect(self._delete)
        self.transfer_btn = QPushButton('导入/导出' if zh else 'Import / Export')
        apply_button(self.transfer_btn, 'ghost', compact=True)
        transfer_menu = QMenu(self.transfer_btn)
        transfer_menu.addAction('导出服务器连接…' if zh else 'Export SSH servers…', self._export_servers)
        transfer_menu.addAction('导入服务器连接…' if zh else 'Import SSH servers…', self._import_servers)
        self.transfer_btn.setMenu(transfer_menu)
        for b in (self.add_btn, self.clone_btn, self.edit_btn, self.copy_ssh_btn, self.test_btn, self.del_btn, self.transfer_btn):
            b.setAutoDefault(False)
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        close_btn = QPushButton('完成' if zh else 'Done')
        apply_button(close_btn, 'primary', compact=True)
        close_btn.setAutoDefault(False)
        close_btn.setDefault(False)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

        self._clone_shortcut = QShortcut(QKeySequence('Ctrl+D'), self)
        self._clone_shortcut.activated.connect(lambda: self._clone(quick=False))

        self._fill_filter()
        self._reload()

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def done(self, result):
        self._closing = True
        self._cancel_test(silent=True)
        _stop_dialog_enter_anim(self)
        super().done(result)

    def closeEvent(self, event):
        self._closing = True
        self._cancel_test(silent=True)
        _stop_dialog_enter_anim(self)
        super().closeEvent(event)

    def _set_status(self, text: str, tone: str = 'info'):
        if self._closing:
            return
        msg = str(text or '').strip()
        if not msg:
            self.status_label.setVisible(False)
            self.status_label.setText('')
            return
        _style_inline_status(self.status_label, tone)
        self.status_label.setText(msg)
        self.status_label.setVisible(True)

    def _fill_filter(self):
        zh = self.language == 'zh'
        self.category_filter.blockSignals(True)
        cur = self.category_filter.currentData() if self.category_filter.count() else 'all'
        self.category_filter.clear()
        self.category_filter.addItem('全部分类' if zh else 'All', 'all')
        for cat in sorted(self._categories, key=lambda c: (int(c.get('sort') or 0), c.get('name') or '')):
            self.category_filter.addItem(cat.get('name') or DEFAULT_CATEGORY_NAME, cat.get('id'))
        idx = self.category_filter.findData(cur or 'all')
        self.category_filter.setCurrentIndex(idx if idx >= 0 else 0)
        self.category_filter.blockSignals(False)

    def _matches_query(self, server: dict, query: str, cat_names: dict[str, str]) -> bool:
        if not query:
            return True
        q = query.casefold()
        cid = server.get('category_id') or UNCATEGORIZED_ID
        parts = [
            str(server.get('name') or ''),
            str(server.get('host') or ''),
            str(server.get('port') or 22),
            str(server.get('username') or ''),
            str(cat_names.get(cid) or server.get('group') or ''),
            str(server.get('default_log_path') or ''),
        ]
        for svc in server_services(server, only_enabled=False):
            parts.append(str(svc.get('name') or ''))
            parts.append(str(svc.get('log_path') or ''))
        return any(q in p.casefold() for p in parts if p)

    def _server_label(self, server: dict, cat_names: dict[str, str] | None = None) -> str:
        zh = self.language == 'zh'
        names = cat_names if cat_names is not None else category_name_map(self._categories)
        cid = server.get('category_id') or UNCATEGORIZED_ID
        cname = names.get(cid) or server.get('group') or ''
        name = str(server.get('name') or server.get('host') or '')
        prefix = f'[{cname}] ' if (cname and cid != UNCATEGORIZED_ID) else ''
        host = str(server.get('host') or '')
        user = str(server.get('username') or '')
        try:
            port = int(server.get('port') or 22)
        except (TypeError, ValueError):
            port = 22
        addr = f'{user}@{host}:{port}' if (host and port != 22) else (f'{user}@{host}' if host else '')
        services = server_services(server, only_enabled=False)
        svc_count = len(services)
        parts = [f'{prefix}{name}']
        if addr:
            parts.append(addr)
        if svc_count:
            parts.append(f'{svc_count} 个服务' if zh else f'{svc_count} svc')
        if server_auth_method(server) == AUTH_KEY:
            parts.append('密钥' if zh else 'Key')
        elif not server_has_credentials(server):
            parts.append('未存密码' if zh else 'No password')
        state = self._test_states.get(str(server.get('id') or ''))
        if isinstance(state, dict) and state.get('badge'):
            parts.append(str(state['badge']))
        return '  ·  '.join(parts)

    def _server_tooltip(self, server: dict, cat_names: dict[str, str]) -> str:
        zh = self.language == 'zh'
        cid = server.get('category_id') or UNCATEGORIZED_ID
        cname = cat_names.get(cid) or DEFAULT_CATEGORY_NAME
        port = int(server.get('port') or 22)
        auth = ('密钥' if zh else 'Key') if server_auth_method(server) == AUTH_KEY else ('密码' if zh else 'Password')
        lines = [
            f"{'名称' if zh else 'Name'}：{server.get('name') or server.get('host')}",
            f"{'地址' if zh else 'Address'}：{server.get('username')}@{server.get('host')}:{port}",
            f"{'分类' if zh else 'Category'}：{cname}  ·  {'认证' if zh else 'Auth'}：{auth}",
        ]
        services = server_services(server, only_enabled=False)
        if services:
            lines.append(('服务日志：' if zh else 'Services:'))
            for svc in services[:5]:
                lines.append(f"  - {svc.get('name')}: {svc.get('log_path') or '（空）'}")
            if len(services) > 5:
                lines.append(f'  … 共 {len(services)} 个服务' if zh else f'  … {len(services)} total')
        state = self._test_states.get(str(server.get('id') or ''))
        if isinstance(state, dict) and state.get('detail'):
            lines.append('')
            lines.append(str(state['detail']))
        return '\n'.join(lines)

    def _reload(self, *, select_id: str | None = None):
        zh = self.language == 'zh'
        if select_id is None:
            cur = self._current_server()
            select_id = cur.get('id') if cur else None
        self.list.blockSignals(True)
        self.list.clear()
        cid = self.category_filter.currentData() or 'all'
        query = self.search_edit.text().strip() if hasattr(self, 'search_edit') else ''
        cat_names = category_name_map(self._categories)
        shown = 0
        target_row = -1
        for s in self._servers:
            if cid != 'all' and (s.get('category_id') or UNCATEGORIZED_ID) != cid:
                continue
            if not self._matches_query(s, query, cat_names):
                continue
            item = QListWidgetItem(self._server_label(s, cat_names))
            item.setData(Qt.ItemDataRole.UserRole, s.get('id'))
            item.setToolTip(self._server_tooltip(s, cat_names))
            self.list.addItem(item)
            if select_id and s.get('id') == select_id:
                target_row = shown
            shown += 1
        if target_row >= 0:
            self.list.setCurrentRow(target_row)
        elif shown > 0:
            self.list.setCurrentRow(0)
        self.list.blockSignals(False)
        total = len(self._servers)
        if shown == total:
            self.count_label.setText(f'共 {total} 台' if zh else f'{total} hosts')
        else:
            self.count_label.setText(f'显示 {shown} / {total} 台' if zh else f'{shown} / {total} hosts')
        self._sync_action_buttons()

    def _refresh_row_for_server(self, server_id: str) -> None:
        cat_names = category_name_map(self._categories)
        server = next((s for s in self._servers if s.get('id') == server_id), None)
        if server is None:
            return
        for row in range(self.list.count()):
            item = self.list.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == server_id:
                item.setText(self._server_label(server, cat_names))
                item.setToolTip(self._server_tooltip(server, cat_names))
                break

    def _sync_action_buttons(self):
        has_sel = self._current_server() is not None
        testing = self._test_worker is not None and self._test_worker.isRunning()
        for btn in (self.clone_btn, self.edit_btn, self.copy_ssh_btn, self.del_btn):
            btn.setEnabled(has_sel)
        self.test_btn.setEnabled(has_sel or testing)

    def _current_server(self) -> dict | None:
        item = self.list.currentItem()
        if not item:
            return None
        sid = item.data(Qt.ItemDataRole.UserRole)
        return next((s for s in self._servers if s.get('id') == sid), None)

    def _persist(self):
        saved = save_server_store(servers=self._servers, categories=self._categories)
        if isinstance(saved, dict):
            self._servers = list(saved.get('servers') or [])
            if saved.get('categories') is not None:
                self._categories = list(saved.get('categories') or [])
        self._changed = True

    @staticmethod
    def _for_store(data: dict) -> dict:
        item = dict(data or {})
        skip = bool(item.pop('_skip_persist_password', False))
        if skip:
            item.pop('password', None)
            item['password_token'] = ''
        return item

    def _ensure_visible_in_filter(self, server: dict):
        cid = self.category_filter.currentData() or 'all'
        scid = server.get('category_id') or UNCATEGORIZED_ID
        if cid != 'all' and cid != scid:
            self.category_filter.blockSignals(True)
            self.category_filter.setCurrentIndex(0)
            self.category_filter.blockSignals(False)
        query = self.search_edit.text().strip()
        if query and not self._matches_query(server, query, category_name_map(self._categories)):
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)

    def _add(self):
        zh = self.language == 'zh'
        dlg = ServerEditorDialog(self.language, server=None, categories=self._categories, parent=self, mode='add')
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            data = dlg.server_data()
            cats = dlg.categories()
        finally:
            dlg.deleteLater()
        data['id'] = data.get('id') or uuid.uuid4().hex[:12]
        self._categories = cats
        stored = self._for_store(data)
        self._servers.append(stored)
        self._persist()
        self._fill_filter()
        self._ensure_visible_in_filter(stored)
        self._reload(select_id=stored['id'])
        self._set_status(
            f'已新增服务器「{stored.get("name") or stored.get("host")}」'
            if zh else f'Added server "{stored.get("name") or stored.get("host")}"',
            'ok',
        )

    def _export_servers(self):
        from ui.connection_transfer_dialog import open_export_connections_dialog
        zh = self.language == 'zh'
        summary = open_export_connections_dialog(
            self,
            language=self.language,
            default_categories=('ssh_servers',),
        )
        if summary:
            total = sum(int(v) for v in (summary.get('counts') or {}).values())
            self._set_status(
                f'已导出 {total} 项连接配置' if zh else f'Exported {total} connection(s)',
                'ok',
            )

    def _import_servers(self):
        from ui.connection_transfer_dialog import open_import_connections_dialog
        zh = self.language == 'zh'
        result = open_import_connections_dialog(
            self,
            language=self.language,
            preferred_categories=('ssh_servers',),
        )
        if result is None:
            return
        if 'ssh_servers' in result.changed_categories:
            store = load_server_store()
            self._servers = list(store.get('servers') or [])
            self._categories = list(store.get('categories') or [])
            self._changed = True
            self._fill_filter()
            self._reload()
        other = result.changed_categories - {'ssh_servers'}
        if other:
            parent_win = self.parent().window() if self.parent() is not None else None
            if parent_win is not None and hasattr(parent_win, '_on_connections_imported'):
                parent_win._on_connections_imported(other)
        self._set_status(
            f'已导入 {result.total_imported} 项连接（跳过 {result.total_skipped} 项）'
            if zh else
            f'Imported {result.total_imported} connection(s) (skipped {result.total_skipped})',
            'ok',
        )

    def _clone(self, *, quick: bool = False):
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择要复制的服务器' if zh else 'Select a server to clone')
            return
        existing_names = [s.get('name') or '' for s in self._servers]
        draft = clone_server_config(
            server,
            existing_names=existing_names,
            name_suffix='副本' if zh else 'Copy',
            generate_id=quick,
        )
        if quick:
            stored = self._for_store(draft)
            self._servers.append(stored)
            self._persist()
            self._fill_filter()
            self._ensure_visible_in_filter(stored)
            self._reload(select_id=stored['id'])
            self._set_status(
                f'已快速复制连接为「{stored.get("name")}」（保留分类、服务与已存凭据）'
                if zh else
                f'Duplicated connection as "{stored.get("name")}"',
                'ok',
            )
            return
        dlg = ServerEditorDialog(self.language, server=draft, categories=self._categories, parent=self, mode='clone')
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            data = dlg.server_data()
            cats = dlg.categories()
        finally:
            dlg.deleteLater()
        data['id'] = data.get('id') or uuid.uuid4().hex[:12]
        self._categories = cats
        stored = self._for_store(data)
        self._servers.append(stored)
        self._persist()
        self._fill_filter()
        self._ensure_visible_in_filter(stored)
        self._reload(select_id=stored['id'])
        self._set_status(
            f'已复制连接并新增「{stored.get("name") or stored.get("host")}」'
            if zh else f'Cloned and added "{stored.get("name") or stored.get("host")}"',
            'ok',
        )

    def _edit(self):
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if zh else 'Select a server')
            return
        dlg = ServerEditorDialog(self.language, server=server, categories=self._categories, parent=self, mode='edit')
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            data = dlg.server_data()
            cats = dlg.categories()
        finally:
            dlg.deleteLater()
        sid = server.get('id')
        data['id'] = sid
        self._categories = cats
        updated = self._for_store(data)
        self._servers = [updated if s.get('id') == sid else s for s in self._servers]
        self._test_states.pop(str(sid or ''), None)
        self._persist()
        self._fill_filter()
        self._reload(select_id=sid)
        self._set_status(
            f'已保存服务器「{updated.get("name") or updated.get("host")}」'
            if zh else f'Saved server "{updated.get("name") or updated.get("host")}"',
            'ok',
        )

    def _copy_ssh_command(self):
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            return
        cmd = format_ssh_command(server)
        if not cmd:
            self._set_status('该服务器主机地址为空，无法生成 SSH 命令' if zh else 'Host is empty', 'err')
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(cmd)
        self._set_status(
            f'已复制 SSH 命令（不含密码）：{cmd}' if zh else f'Copied SSH command (no password): {cmd}',
            'ok',
        )

    def _copy_host_address(self):
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            return
        host = str(server.get('host') or '').strip()
        if not host:
            return
        port = int(server.get('port') or 22)
        text = f'{host}:{port}' if port != 22 else host
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        self._set_status(f'已复制主机地址：{text}' if zh else f'Copied host: {text}', 'ok')

    def _delete(self):
        server = self._current_server()
        if not server:
            return
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '删除服务器' if zh else 'Delete server',
            f'确定删除「{server.get("name") or server.get("host")}」？' if zh else f'Delete {server.get("name")}?',
            confirm_text='删除' if zh else 'Delete',
            danger=True,
        ):
            return
        sid = server.get('id')
        if self._testing_server_id == sid:
            self._cancel_test(silent=True)
        self._test_states.pop(str(sid or ''), None)
        self._servers = [s for s in self._servers if s.get('id') != sid]
        self._persist()
        self._reload()

    def _show_item_menu(self, point):
        item = self.list.itemAt(point)
        if item is None:
            return
        self.list.setCurrentItem(item)
        server = self._current_server()
        if not server:
            return
        zh = self.language == 'zh'
        sid = server.get('id')
        testing_this = (
            self._test_worker is not None
            and self._test_worker.isRunning()
            and self._testing_server_id == sid
        )
        menu = QMenu(self)
        if testing_this:
            menu.addAction('取消测试' if zh else 'Cancel test', lambda: self._cancel_test(silent=False))
        else:
            menu.addAction('测试连接' if zh else 'Test connection', lambda: self._test(server_override=server))
        menu.addAction('编辑' if zh else 'Edit', self._edit)
        menu.addSeparator()
        menu.addAction('复制并编辑…' if zh else 'Clone and edit…', lambda: self._clone(quick=False))
        menu.addAction('直接创建副本' if zh else 'Quick duplicate', lambda: self._clone(quick=True))
        menu.addSeparator()
        menu.addAction('复制 SSH 命令' if zh else 'Copy SSH command', self._copy_ssh_command)
        menu.addAction('复制主机地址' if zh else 'Copy host address', self._copy_host_address)
        menu.addSeparator()
        menu.addAction('删除' if zh else 'Delete', self._delete)
        menu.exec(self.list.viewport().mapToGlobal(point))

    def _restore_test_btn(self):
        try:
            zh = self.language == 'zh'
            self.test_btn.setText('测试连接' if zh else 'Test')
            set_button_busy(self.test_btn, False)
            self._sync_action_buttons()
        except RuntimeError:
            pass

    def _cancel_test(self, *, silent: bool = False):
        self._test_gen += 1
        worker = self._test_worker
        fin_cb = self._test_finished_cb
        prev_sid = self._testing_server_id
        self._test_worker = None
        self._test_finished_cb = None
        self._testing_server_id = None
        if worker is not None:
            _retire_ssh_test_worker(worker, cancel=True, disconnect_finished=fin_cb)
        if prev_sid:
            cur_state = self._test_states.get(prev_sid)
            if isinstance(cur_state, dict) and cur_state.get('state') == 'testing':
                self._test_states.pop(prev_sid, None)
            if not self._closing:
                self._refresh_row_for_server(prev_sid)
        self._restore_test_btn()
        if not silent and not self._closing:
            zh = self.language == 'zh'
            self._set_status('已取消连接测试' if zh else 'Connection test cancelled', 'info')

    def _test(self, _checked: bool = False, *, server_override: dict | None = None):
        zh = self.language == 'zh'
        if self._test_worker is not None and self._test_worker.isRunning():
            if server_override is None or server_override.get('id') == self._testing_server_id:
                self._cancel_test(silent=False)
                return
            self._cancel_test(silent=True)
        server = server_override or self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if zh else 'Select a server')
            return
        if not paramiko_available():
            self._set_status('未安装 paramiko，无法测试 SSH' if zh else 'paramiko missing', 'err')
            return
        if not server_has_credentials(server):
            self._set_status(
                '该服务器未保存密码，请先「编辑」并保存密码后再测'
                if zh else
                'No saved password; edit the server first',
                'err',
            )
            return
        sid = str(server.get('id') or '')
        name = str(server.get('name') or server.get('host') or '')
        self._test_gen += 1
        gen = self._test_gen
        self._testing_server_id = sid
        self._test_states[sid] = {
            'state': 'testing',
            'badge': '测试中…' if zh else 'Testing…',
            'detail': '',
        }
        self._refresh_row_for_server(sid)
        self.test_btn.setText('取消测试' if zh else 'Cancel test')
        set_button_busy(self.test_btn, True)
        self._sync_action_buttons()
        self._set_status(
            f'正在测试「{name}」（{server.get("username")}@{server.get("host")}:{int(server.get("port") or 22)}）…'
            if zh else
            f'Testing "{name}" ({server.get("username")}@{server.get("host")}:{int(server.get("port") or 22)})…',
            'busy',
        )

        def _on_ok(result: dict):
            if gen != self._test_gen or self._closing:
                return
            ms = int((result or {}).get('elapsed_ms') or 0)
            detail = format_connection_ok(result, self.language)
            self._test_states[sid] = {
                'state': 'ok',
                'badge': f'✓ {ms} ms',
                'detail': detail,
            }
            self._refresh_row_for_server(sid)
            self._set_status('✓ ' + detail.replace('\n', '  ·  '), 'ok')

        def _on_err(message: str):
            if gen != self._test_gen or self._closing:
                return
            msg = message or ('连接失败' if zh else 'Connection failed')
            self._test_states[sid] = {
                'state': 'err',
                'badge': '✗ 失败' if zh else '✗ Failed',
                'detail': msg,
            }
            self._refresh_row_for_server(sid)
            self._set_status(f'✗ 「{name}」{msg}', 'err')

        def _on_cancelled():
            if gen != self._test_gen or self._closing:
                return
            self._test_states.pop(sid, None)
            self._refresh_row_for_server(sid)
            self._set_status('已取消连接测试' if zh else 'Connection test cancelled', 'info')

        def _on_finished():
            if gen != self._test_gen:
                return
            self._test_worker = None
            self._test_finished_cb = None
            self._testing_server_id = None
            if not self._closing:
                self._restore_test_btn()

        self._test_finished_cb = _on_finished
        self._test_worker = _start_managed_ssh_test(
            server,
            password_override=None,
            timeout_sec=15,
            on_ok=_on_ok,
            on_err=_on_err,
            on_cancelled=_on_cancelled,
            on_finished=_on_finished,
        )

    def _manage_categories(self):
        dlg = CategoryManageDialog(self.language, self._categories, self._servers, parent=self)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            cats, servers = dlg.result_data()
        finally:
            dlg.deleteLater()
        self._categories = cats
        self._servers = servers
        self._persist()
        self._fill_filter()
        self._reload()

    def result_data(self) -> tuple[list[dict], list[dict], bool]:
        return list(self._servers), list(self._categories), self._changed


class CommandHistoryDialog(QDialog):
    """历史命令弹框：按日期展示，右键带入/对当前终端执行。"""

    insert_requested = pyqtSignal(str)
    send_requested = pyqtSignal(str)

    def __init__(self, language='zh', parent=None):
        super().__init__(parent)
        self.language = language
        zh = language == 'zh'
        self.setObjectName('cmd-history-dialog')
        self.setWindowTitle('命令历史' if zh else 'Command history')
        clamp_dialog_geometry(self, 860, 560, min_width=560, min_height=420)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)
        title = QLabel('命令历史' if zh else 'Command history')
        title.setObjectName('dialog-title')
        root.addWidget(title)
        hint = QLabel(
            '双击或点「填入命令框」写入下方输入框；右键可对当前终端执行所选命令。仅保存在本机。'
            if zh else
            'Double-click to fill command bar; right-click to run on current terminal. Local only.'
        )
        hint.setObjectName('field-hint')
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.list = QTreeWidget()
        self.list.setObjectName('ops-cmd-history-list')
        self.list.setHeaderLabels(['时间', '命令', '主机'] if zh else ['Time', 'Command', 'Host'])
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setAlternatingRowColors(True)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.itemDoubleClicked.connect(self._on_double)
        hdr = self.list.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.list.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        root.addWidget(self.list, 1)
        row = QHBoxLayout()
        fill_btn = QPushButton('填入命令框' if zh else 'Fill bar')
        apply_button(fill_btn, 'secondary', compact=True)
        fill_btn.setToolTip('将选中命令填入终端输入框' if zh else 'Fill command into terminal bar')
        fill_btn.clicked.connect(self._emit_insert)
        send_btn = QPushButton('执行到当前终端' if zh else 'Run on current terminal')
        apply_button(send_btn, 'primary', compact=True)
        send_btn.setToolTip('对当前终端执行所选命令' if zh else 'Run selected command on current terminal')
        send_btn.clicked.connect(self._emit_send)
        clear_btn = QPushButton('清空历史' if zh else 'Clear')
        apply_button(clear_btn, 'ghost', compact=True)
        clear_btn.setToolTip('清空本机命令历史' if zh else 'Clear local command history')
        clear_btn.clicked.connect(self._clear)
        close_btn = QPushButton('关闭' if zh else 'Close')
        apply_button(close_btn, 'ghost', compact=True)
        close_btn.setToolTip('关闭' if zh else 'Close')
        close_btn.clicked.connect(self.accept)
        row.addWidget(fill_btn)
        row.addWidget(send_btn)
        row.addWidget(clear_btn)
        row.addStretch(1)
        row.addWidget(close_btn)
        root.addLayout(row)
        self._reload()

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def _reload(self):
        self.list.clear()
        items = list(reversed(load_history()))
        for it in items:
            ts = str(it.get('ts') or '')
            # 2026-07-23T12:00:00 -> 07-23 12:00
            display_ts = ts.replace('T', ' ')
            if len(display_ts) >= 16:
                display_ts = display_ts[5:16]
            cmd = str(it.get('cmd') or '')
            host = str(it.get('host') or '')
            row = QTreeWidgetItem([display_ts, cmd, host])
            row.setData(0, Qt.ItemDataRole.UserRole, cmd)
            row.setToolTip(1, cmd)
            self.list.addTopLevelItem(row)

    def _current_cmd(self) -> str:
        item = self.list.currentItem()
        if not item:
            return ''
        return str(item.data(0, Qt.ItemDataRole.UserRole) or item.text(1) or '').strip()

    def _on_double(self, *_):
        self._emit_insert()

    def _emit_insert(self):
        cmd = self._current_cmd()
        if cmd:
            self.insert_requested.emit(cmd)

    def _emit_send(self):
        cmd = self._current_cmd()
        if cmd:
            self.send_requested.emit(cmd)

    def _menu(self, pos):
        item = self.list.itemAt(pos)
        if item is None:
            return
        self.list.setCurrentItem(item)
        zh = self.language == 'zh'
        menu = QMenu(self)
        a1 = menu.addAction('填入命令框' if zh else 'Fill command bar')
        a2 = menu.addAction('执行到当前终端' if zh else 'Run on current terminal')
        a3 = menu.addAction('复制命令' if zh else 'Copy')
        chosen = menu.exec(self.list.mapToGlobal(pos))
        cmd = self._current_cmd()
        if not cmd:
            return
        if chosen is a1:
            self.insert_requested.emit(cmd)
        elif chosen is a2:
            self.send_requested.emit(cmd)
        elif chosen is a3:
            from PyQt6.QtWidgets import QApplication
            QApplication.clipboard().setText(cmd)

    def _clear(self):
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '清空历史' if zh else 'Clear history',
            '确定清空本机命令历史？' if zh else 'Clear all local command history?',
            confirm_text='清空' if zh else 'Clear',
            danger=True,
        ):
            return
        save_history([])
        self._reload()


class OpsLogPanel(QWidget):
    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        self._servers: list[dict] = []
        self._categories: list[dict] = []
        self._category_filter = 'all'  # all | category_id
        self._running = False
        self._export_gen = 0
        self._export_cancel_event: threading.Event | None = None
        self._export_cancel_requested = False
        self._log_file_sizes: dict[tuple[str, str], int] = {}
        self._ops_loading = None
        self._export_loading_token: int | None = None
        self._export_started_at: float = 0.0
        self._export_total_jobs: int = 0
        self._export_total_hosts: int = 0
        self._export_workers_used: int = 1
        self._export_done_jobs: int = 0
        self._export_ok_jobs: int = 0
        self._export_fail_jobs: int = 0
        self._export_hits_total: int = 0
        self._export_done_keys: set[str] = set()
        self._export_single_target_name: str = ''
        self._export_single_remote_size: int = 0
        self._export_latest_progress: dict | None = None
        self._export_source_mode: str = 'export'  # session | export
        self._pending_preview_row: int | None = None
        self._export_tick_timer = QTimer(self)
        self._export_tick_timer.setInterval(1000)
        self._export_tick_timer.timeout.connect(self._on_export_elapsed_tick)
        self._term_grep_term = None
        self._term_grep_gen = 0
        self._term_grep_started_at: float = 0.0
        self._term_grep_size: int = 0
        self._term_grep_start_row: int = 0
        self._term_grep_prompt: str = ''
        self._term_grep_saw_output = False
        self._term_grep_rx_count: int = 0
        self._term_grep_tick_timer = QTimer(self)
        self._term_grep_tick_timer.setInterval(1000)
        self._term_grep_tick_timer.timeout.connect(self._on_term_grep_tick)
        self._term_grep_idle_timer = QTimer(self)
        self._term_grep_idle_timer.setSingleShot(True)
        self._term_grep_idle_timer.timeout.connect(self._on_term_grep_idle_check)
        self._session_capture_mode: str = ''  # '' | 'export' | 'term_grep'
        self._download_gen = 0
        self._downloading = False
        self._download_cancel_event: threading.Event | None = None
        self._download_handles_lock = threading.Lock()
        self._download_handles: list[object] = []
        self._download_owner_client = None
        self._download_started_at: float = 0.0
        self._download_last_sample: tuple[float, int] = (0.0, 0)
        self._download_speed_bps: float = 0.0
        self._download_loading_token: int | None = None
        self._download_target_name: str = ''
        self._download_saved_path: str = ''
        self._download_remote_path: str = ''
        self._pick_log_worker: _Worker | None = None
        # 会话状态全部挂在终端标签上，禁止全局共用连接
        self._active_term_index: int | None = None
        self._restoring_session = False
        self._worker: _Worker | None = None
        self._worker_purpose = ''
        self._query_worker: _LinuxQueryWorker | None = None
        self._ssh_test_worker: _SshTestWorker | None = None
        self._ssh_test_finished_cb = None
        self._ssh_test_gen = 0
        self._closing = False
        self._harness_allowed_cmds: list[str] = []
        self._executor = ThreadPoolExecutor(max_workers=2)
        self._bridge = _ExportBridge(self)
        self._bridge.result_ready.connect(self._on_result_row, Qt.ConnectionType.QueuedConnection)
        self._bridge.finished.connect(self._on_export_finished, Qt.ConnectionType.QueuedConnection)
        self._bridge.failed.connect(self._on_export_failed, Qt.ConnectionType.QueuedConnection)
        self._bridge.progress_updated.connect(self._on_export_progress, Qt.ConnectionType.QueuedConnection)
        self._bridge.download_progress.connect(self._on_download_progress, Qt.ConnectionType.QueuedConnection)
        self._bridge.download_finished.connect(self._on_download_finished, Qt.ConnectionType.QueuedConnection)
        self._bridge.download_failed.connect(self._on_download_failed, Qt.ConnectionType.QueuedConnection)
        self._setup_ui()
        self.set_language(language)
        self._reload_servers()
        self._load_settings_to_ui()
        self._set_session_connected(False)
        # 主题切换时刷新终端控制台岛配色
        try:
            from ui.theme_manager import ThemeManager
            ThemeManager.instance().add_listener(self._on_theme_changed_for_terms)
        except Exception:
            pass

    # ── UI ──────────────────────────────────────────────

    # ── 多标签终端 / 每会话独立连接与左侧上下文 ───────────
    def _new_session_dict(self, widget) -> dict:
        return {
            'widget': widget,
            'client': None,
            'server_id': None,
            'remote_cwd': '/',
            'remote_entries': [],
            'log_path': '',
            'log_file': '',
            'service_path': '',
            'service_name': '',
            'keyword': '',
            'context_lines': 20,
            'connected': False,
            'title': '',
            # Stable identity for callbacks; the tab index is display-only and
            # shifts whenever a tab is closed.
            'session_id': uuid.uuid4().hex,
            'gen': 0,
            'closed': False,
        }


    def _session_index_label(self, index: int | None = None) -> int:
        if index is None:
            index = self.term_tabs.currentIndex() if hasattr(self, 'term_tabs') else 0
        return max(1, int(index) + 1)

    def _session_tab_title(self, index: int | None = None, *, connected: bool | None = None) -> str:
        zh = self.language == 'zh'
        n = self._session_index_label(index)
        if connected is None:
            sess = None
            if hasattr(self, '_term_sessions') and index is not None and 0 <= index < len(self._term_sessions):
                sess = self._term_sessions[index]
            elif index is None:
                sess = self._current_session()
            connected = bool(sess and sess.get('client') and sess.get('connected'))
        if zh:
            return f'会话 {n} · {"已连接" if connected else "未连接"}'
        return f'Session {n} · {"Connected" if connected else "Disconnected"}'

    def _tab_close_tooltip(self) -> str:
        return (
            '关闭此 SSH 会话（将断开连接）'
            if self.language == 'zh' else
            'Close this SSH session (will disconnect)'
        )

    def _apply_tab_chrome(self, index: int, *, connected: bool | None = None):
        if not hasattr(self, 'term_tabs') or index < 0 or index >= self.term_tabs.count():
            return
        title = self._session_tab_title(index, connected=connected)
        self.term_tabs.setTabText(index, title)
        self.term_tabs.setTabToolTip(index, self._tab_close_tooltip())
        if 0 <= index < len(getattr(self, '_term_sessions', [])):
            self._term_sessions[index]['title'] = title

    def _on_worker_finished(self):
        """Clear the shared worker slot and repaint the current tab's buttons."""
        self._worker = None
        self._worker_purpose = ''
        self._refresh_header_session_status()

    def _refresh_header_session_status(self):
        if not hasattr(self, 'header_status'):
            return
        zh = self.language == 'zh'
        has_tab = bool(getattr(self, '_term_sessions', None)) and hasattr(self, 'term_tabs') and self.term_tabs.count() > 0
        idx = self.term_tabs.currentIndex() if hasattr(self, 'term_tabs') else 0
        n = self._session_index_label(idx)
        sess = (self._current_session() or {}) if has_tab else {}
        connected = bool(sess.get('client') and sess.get('connected'))
        connecting = bool(sess.get('connecting'))
        disconnecting = bool(sess.get('disconnecting'))
        busy = connecting or disconnecting
        # Single-flight connection worker: a connection started from another
        # tab makes this tab's button unusable, so say why instead of failing.
        worker = getattr(self, '_worker', None)
        busy_other = bool(worker is not None and worker.isRunning() and not busy)

        # Everything below is derived from the *current tab's own* session; a
        # global "some session exists" flag would desync the moment tabs switch.
        if not has_tab:
            state = '请选择或新建终端' if zh else 'Select or create a terminal'
        elif connecting:
            state = '正在连接…' if zh else 'Connecting…'
        elif disconnecting:
            state = '正在断开…' if zh else 'Disconnecting…'
        elif busy_other:
            if getattr(self, '_worker_purpose', '') == 'connect':
                state = '其他会话正在连接…' if zh else 'Another session is connecting…'
            else:
                state = '后台任务进行中…' if zh else 'Background task running…'
        else:
            state = '已连接' if connected else '未连接'
        self.header_status.setText(f'会话 {n} · {state}' if has_tab else state)

        if hasattr(self, 'connect_btn'):
            self.connect_btn.setEnabled(has_tab and not busy and not connected and not busy_other)
        if hasattr(self, 'disconnect_btn'):
            # A background listing/log read also blocks disconnect: the worker
            # owns this terminal's client until it finishes.
            self.disconnect_btn.setEnabled(has_tab and not busy and connected and not busy_other)
        if hasattr(self, 'term_status_dot'):
            self.term_status_dot.setProperty('termConnected', bool(connected))
            style = self.term_status_dot.style()
            if style is not None:
                style.unpolish(self.term_status_dot)
                style.polish(self.term_status_dot)
            self.term_status_dot.update()
        if hasattr(self, 'term_session_info'):
            srv = sess.get('server_id') or ''
            st_str = state if has_tab else ('请选择终端' if zh else 'No terminal')
            self.term_session_info.setText(f'会话 {n} ({srv}) · {st_str}' if srv else f'会话 {n} · {st_str}' if has_tab else st_str)

    def _session_hint(self, text: str):
        """Short, non-modal feedback that always names its terminal."""
        if hasattr(self, 'toolbar_hint') and text:
            self.toolbar_hint.setText(text)

    def _find_session(self, session_id: str) -> dict | None:
        """Look a session up by stable id; tab indexes are display-only."""
        if not session_id:
            return None
        for sess in getattr(self, '_term_sessions', []):
            if sess.get('session_id') == session_id:
                return sess
        return None

    def _resolve_target_session(self, session_id: str, gen: int) -> dict | None:
        """The session this callback owns, or None when it is stale."""
        sess = self._find_session(session_id)
        if sess is None or sess.get('closed'):
            return None
        if int(sess.get('gen', 0)) != int(gen):
            return None
        return sess

    def _on_terminal_dropped_widget(self, widget):
        """Resolve the current session from the widget that reported the drop."""
        for sess in getattr(self, '_term_sessions', []):
            if sess.get('widget') is widget:
                self._on_terminal_dropped(sess.get('session_id') or '')
                return
        # The widget no longer belongs to any session: nothing to update.

    def _on_terminal_dropped(self, session_id: str):
        """Remote-side drop; a user-initiated disconnect never reports here."""
        sess = self._find_session(session_id)
        if sess is None or sess.get('closed'):
            return
        if sess.get('disconnecting'):
            return
        if not sess.get('connected') and not sess.get('connecting'):
            return  # already idle; a duplicate late signal must not spam
        sess['client'] = None
        sess['connected'] = False
        sess['connecting'] = False
        sess['remote_entries'] = []
        try:
            index = self._term_sessions.index(sess)
        except ValueError:
            return
        self._apply_tab_chrome(index, connected=False)
        self._refresh_header_session_status()
        zh = self.language == 'zh'
        self._session_hint(f'会话 {index + 1} 远端连接已断开' if zh
                           else f'Session {index + 1} disconnected by remote')
        if self.term_tabs.currentIndex() == index:
            self._console_append('[远端连接已断开，请重新连接]' if zh else '[remote closed]')

    def _create_terminal_tab(self, title: str = '会话', *, copy_from_current: bool = False):
        from ui.ssh_terminal import SshTerminalWidget
        term = SshTerminalWidget()
        term.setMinimumHeight(220)
        if getattr(self, 'term_tabs', None) is not None and self.term_tabs.count() > 0:
            self._save_session_at(self.term_tabs.currentIndex())
        idx = self.term_tabs.addTab(term, title)
        sess = self._new_session_dict(term)
        # Bind once, to the widget - not to a session id. The last-tab rebuild
        # swaps the session dict but keeps the same widget, so a widget lookup
        # still resolves the *current* session.
        term.connection_closed.connect(
            lambda w=term: self._on_terminal_dropped_widget(w))
        # title finalized after append so index-based naming is stable
        sess['title'] = title
        if copy_from_current and self._term_sessions:
            prev_idx = self._active_term_index
            if prev_idx is None or not (0 <= prev_idx < len(self._term_sessions)):
                prev_idx = len(self._term_sessions) - 1
            prev = self._term_sessions[prev_idx]
            for k in ('server_id', 'log_path', 'log_file', 'service_path', 'service_name', 'keyword', 'context_lines'):
                sess[k] = prev.get(k)
        self._term_sessions.append(sess)
        self._apply_tab_chrome(idx, connected=False)
        self.term_tabs.blockSignals(True)
        self.term_tabs.setCurrentIndex(idx)
        self.term_tabs.blockSignals(False)
        self._active_term_index = idx
        self.terminal = term
        self.console = term
        self._restore_session_at(idx)
        self._refresh_header_session_status()
        return term

    def _current_session(self) -> dict | None:
        if not hasattr(self, '_term_sessions') or not self._term_sessions:
            return None
        idx = self.term_tabs.currentIndex() if hasattr(self, 'term_tabs') else 0
        if idx < 0 or idx >= len(self._term_sessions):
            idx = max(0, len(self._term_sessions) - 1)
        return self._term_sessions[idx]

    def _session_client(self):
        sess = self._current_session()
        return sess.get('client') if sess else None

    @property
    def _client(self):
        return self._session_client()

    @_client.setter
    def _client(self, value):
        sess = self._current_session()
        if sess is not None:
            sess['client'] = value
            sess['connected'] = bool(value)

    @property
    def _session_server_id(self):
        sess = self._current_session()
        return sess.get('server_id') if sess else None

    @_session_server_id.setter
    def _session_server_id(self, value):
        sess = self._current_session()
        if sess is not None:
            sess['server_id'] = value

    @property
    def _remote_cwd(self):
        sess = self._current_session()
        return (sess.get('remote_cwd') if sess else '/') or '/'

    @_remote_cwd.setter
    def _remote_cwd(self, value):
        sess = self._current_session()
        if sess is not None:
            sess['remote_cwd'] = value or '/'

    def _current_terminal(self):
        sess = self._current_session()
        if sess and sess.get('widget') is not None:
            return sess['widget']
        w = self.term_tabs.currentWidget() if hasattr(self, 'term_tabs') else None
        return w if w is not None else getattr(self, 'terminal', None)

    def _focus_current_terminal(self):
        """聚焦当前终端：回到底部、同步 PTY 尺寸并立即点亮光标。"""
        term = self._current_terminal()
        if term is None:
            return
        view = getattr(term, 'view', term)
        try:
            sb = view.verticalScrollBar()
            if sb is not None:
                sb.setValue(sb.maximum())
        except Exception:
            pass
        try:
            view.setFocus(Qt.FocusReason.OtherFocusReason)
            QTimer.singleShot(0, lambda v=view: v.setFocus(Qt.FocusReason.OtherFocusReason))
            if hasattr(view, '_apply_pty_resize'):
                view._apply_pty_resize()
            if hasattr(view, 'viewport'):
                view.viewport().update()
        except Exception:
            pass

    def _save_session_at(self, index: int):
        if index is None or index < 0 or index >= len(getattr(self, '_term_sessions', [])):
            return
        if self._restoring_session:
            return
        sess = self._term_sessions[index]
        if hasattr(self, 'server_combo'):
            sid = self.server_combo.currentData()
            if sid:
                sess['server_id'] = sid
        if hasattr(self, 'log_path_edit'):
            sess['log_path'] = self.log_path_edit.text().strip()
        if hasattr(self, 'log_file_combo') and self.log_file_combo.count():
            data = self.log_file_combo.currentData()
            sess['log_file'] = str(data or '').strip()
        if hasattr(self, 'service_combo'):
            sess['service_name'] = self.service_combo.currentText().strip()
            sess['service_path'] = str(self.service_combo.currentData() or '').strip()
        if hasattr(self, 'keyword_edit'):
            sess['keyword'] = self.keyword_edit.text()
        if hasattr(self, 'context_spin'):
            try:
                sess['context_lines'] = int(self.context_spin.value())
            except Exception:
                pass
        if hasattr(self, 'path_edit'):
            cwd = self.path_edit.text().strip()
            if cwd:
                sess['remote_cwd'] = cwd

    def _restore_session_at(self, index: int):
        if index is None or index < 0 or index >= len(getattr(self, '_term_sessions', [])):
            return
        self._restoring_session = True
        try:
            sess = self._term_sessions[index]
            term = sess.get('widget')
            self.terminal = term
            self.console = term
            for i in range(self.term_tabs.count()):
                w = self.term_tabs.widget(i)
                view = getattr(w, 'view', None)
                if view is not None and hasattr(view, 'set_ui_active'):
                    view.set_ui_active(i == index)
            prefer = sess.get('server_id')
            if prefer and hasattr(self, 'server_combo'):
                self.server_combo.blockSignals(True)
                idx = self.server_combo.findData(prefer)
                if idx >= 0:
                    self.server_combo.setCurrentIndex(idx)
                self.server_combo.blockSignals(False)
            server = self._current_server()
            self._refresh_service_combo(server)
            if hasattr(self, 'service_combo') and sess.get('service_name'):
                self.service_combo.blockSignals(True)
                found = False
                for i in range(self.service_combo.count()):
                    if self.service_combo.itemText(i) == sess.get('service_name'):
                        self.service_combo.setCurrentIndex(i)
                        found = True
                        break
                if not found and sess.get('service_path'):
                    for i in range(self.service_combo.count()):
                        if self.service_combo.itemData(i) == sess.get('service_path'):
                            self.service_combo.setCurrentIndex(i)
                            break
                self.service_combo.blockSignals(False)
            if hasattr(self, 'log_path_edit'):
                path = sess.get('log_path') or ''
                if not path and sess.get('service_path'):
                    path = sess.get('service_path') or ''
                self.log_path_edit.blockSignals(True)
                self.log_path_edit.setText(path)
                self.log_path_edit.blockSignals(False)
            if hasattr(self, 'keyword_edit'):
                self.keyword_edit.setText(sess.get('keyword') or '')
            if hasattr(self, 'context_spin') and sess.get('context_lines') is not None:
                try:
                    self.context_spin.setValue(int(sess.get('context_lines') or 20))
                except Exception:
                    pass
            if hasattr(self, 'path_edit'):
                self.path_edit.setText(sess.get('remote_cwd') or '/')
            self._fill_remote_tree(sess.get('remote_entries') or [])
            prefer_file = sess.get('log_file') or ''
            if sess.get('client') and (sess.get('log_path') or prefer_file):
                self._refresh_log_file_combo()
            elif prefer_file and hasattr(self, 'log_file_combo'):
                self._set_log_file_combo_items([{
                    'name': prefer_file.rsplit('/', 1)[-1],
                    'path': prefer_file,
                    'mtime_text': '',
                    'size_text': '',
                }], prefer_path=prefer_file)
            connected = bool(sess.get('client') and sess.get('connected'))
            self._set_session_connected(connected)
            self._update_session_status_label(sess)
            self._apply_tab_chrome(index, connected=connected)
            self._refresh_header_session_status()
            self._refresh_output_context()
            if term is not None:
                term.setFocus()
        finally:
            self._restoring_session = False

    def _update_session_status_label(self, sess: dict | None = None):
        zh = self.language == 'zh'
        sess = sess or self._current_session() or {}
        if not sess.get('client'):
            self.session_status.setText('未连接 · 本标签独立会话' if zh else 'Disconnected · per-tab session')
            return
        sid = sess.get('server_id')
        server = next((s for s in self._servers if s.get('id') == sid), None) if sid else None
        name = (server or {}).get('name') or (server or {}).get('host') or ''
        host = (server or {}).get('host') or ''
        cwd = sess.get('remote_cwd') or '/'
        alive = False
        w = sess.get('widget')
        if w is not None:
            alive = bool(getattr(w, 'shell_alive', False))
        if zh:
            self.session_status.setText(
                f'已连接 · {name} · {host} · cwd {cwd}' + (' · 终端就绪' if alive else ' · 终端未就绪')
            )
        else:
            self.session_status.setText(f'Connected · {name} · {cwd}')

    def _on_term_tab_changed(self, index: int):
        prev = self._active_term_index
        if prev is not None and prev != index:
            self._save_session_at(prev)
            if self._session_capture_mode == 'term_grep':
                self._stop_term_grep_wait(clear_ui=True)
        self._active_term_index = index
        self._restore_session_at(index)
        # The buttons must describe the newly selected terminal immediately;
        # this is the switch that used to leave stale state behind.
        self._refresh_header_session_status()
        if index >= 0:
            sess = self._current_session() or {}
            connected = bool(sess.get('client') and sess.get('connected'))
            zh = self.language == 'zh'
            self._session_hint(f"会话 {index + 1} · {'已连接' if connected else '未连接'}"
                               if zh else f"Session {index + 1} · {'connected' if connected else 'disconnected'}")

    def _close_session_resources(self, sess: dict | None):
        if not sess:
            return
        w = sess.get('widget')
        if w is not None and getattr(self, '_term_grep_term', None) is w:
            self._stop_term_grep_wait(clear_ui=True)
        if w is not None and getattr(self, '_query_wait_term', None) is w:
            # A pending read-only query is waiting on this terminal. End the
            # wait now instead of leaving the button busy for the full timeout.
            self._finish_query_wait('会话已断开，查询已取消' if self.language == 'zh'
                                    else 'Session closed; query cancelled')
        client = sess.get('client')
        if client is not None and getattr(self, '_downloading', False) and self._download_owner_client is client:
            self._cancel_remote_download(silent=True)
        if w is not None:
            try:
                w.detach()
            except Exception:
                pass
        if client is not None:
            try:
                close_ssh_client(client)
            except Exception:
                pass
        sess['client'] = None
        sess['connected'] = False
        sess['remote_entries'] = []

    def _close_term_tab(self, index: int):
        if index < 0 or index >= self.term_tabs.count():
            return
        zh = self.language == 'zh'
        if self.term_tabs.count() <= 1:
            if 0 <= index < len(self._term_sessions):
                old = self._term_sessions[index]
                old['gen'] = int(old.get('gen', 0)) + 1
                old['closed'] = True
                self._close_session_resources(old)
                self._term_sessions[index] = self._new_session_dict(self.term_tabs.widget(index))
                self._apply_tab_chrome(index, connected=False)
            self._active_term_index = index
            self._restore_session_at(index)
            self._refresh_header_session_status()
            self._console_append('[本会话已断开，标签仍保留]' if zh else '[session disconnected]')
            return
        if 0 <= index < len(self._term_sessions):
            closing = self._term_sessions[index]
            # Invalidate first: a connection still in flight must not land here.
            closing['gen'] = int(closing.get('gen', 0)) + 1
            closing['closed'] = True
            self._close_session_resources(closing)
            del self._term_sessions[index]
        self.term_tabs.blockSignals(True)
        self.term_tabs.removeTab(index)
        self.term_tabs.blockSignals(False)
        new_idx = min(index, self.term_tabs.count() - 1)
        self._active_term_index = new_idx
        self.term_tabs.setCurrentIndex(new_idx)
        self._restore_session_at(new_idx)
        # Closing a tab must repaint the buttons for whichever tab remains.
        self._refresh_header_session_status()

    def _add_term_tab(self):
        if self.term_tabs.count() >= 4:
            show_warning(self, 'PengTools', '最多 4 个终端标签（省内存）' if self.language == 'zh' else 'Max 4 terminal tabs')
            return
        n = self.term_tabs.count() + 1
        self._create_terminal_tab(
            f'会话 {n} · 未连接' if self.language == 'zh' else f'Session {n} · Disconnected',
            copy_from_current=True,
        )
        self._console_append(
            f'[新会话{n}] 独立连接；左侧主机/服务/路径与本标签绑定'
            if self.language == 'zh' else
            f'[session {n}] independent connection'
        )

    def _reload_cmd_history(self):
        # 历史已改为弹框；保留空实现兼容
        return

    def _cmd_bar_text(self) -> str:
        if hasattr(self, 'cmd_input') and self.cmd_input is not None:
            return self.cmd_input.text().strip()
        if hasattr(self, 'cmd_history_combo'):
            return self.cmd_history_combo.currentText().strip()
        return ''

    def _set_cmd_bar_text(self, text: str):
        if hasattr(self, 'cmd_input') and self.cmd_input is not None:
            self.cmd_input.setText(text or '')
            self.cmd_input.setFocus()
            self.cmd_input.end(False)
            return
        if hasattr(self, 'cmd_history_combo'):
            self.cmd_history_combo.setEditText(text or '')

    def _send_cmd_bar(self, cmd: str | None = None):
        term = self._current_terminal()
        if term is None or not getattr(term, 'shell_alive', False):
            show_warning(self, 'PengTools', '请先连接服务器' if self.language == 'zh' else 'Connect first')
            return
        text = (cmd if isinstance(cmd, str) else None)
        if text is None:
            text = self._cmd_bar_text()
        text = (text or '').strip()
        if not text:
            return
        host = ''
        server = self._current_server()
        if server:
            host = str(server.get('host') or '')
        term.send_command_line(text)
        append_command(text, host=host)
        self._set_cmd_bar_text('')
        term.setFocus()

    def _linux_query_context(self) -> str:
        term = self._current_terminal()
        if term is None:
            return ''
        try:
            selected = term.textCursor().selectedText().replace('\u2029', '\n').strip()
            if selected:
                return selected[-8000:]
            return (term.toPlainText() or '')[-4000:]
        except Exception:
            return ''

    def _refresh_linux_query_buttons(self):
        if hasattr(self, 'nl_query_btn'):
            self.nl_query_btn.setEnabled(not getattr(self, '_query_generating', False))
        self._refresh_exec_query_button()

    def _refresh_exec_query_button(self, *_args):
        if not hasattr(self, 'exec_query_btn'):
            return
        from tools.linux_guard import inspect_command
        text = self._cmd_bar_text().strip()
        ok, _reason = inspect_command(text) if text else (False, '')
        connected = False
        term = self._current_terminal()
        if term is not None:
            connected = bool(getattr(term, 'shell_alive', False))
        waiting = bool(getattr(self, '_query_wait_term', None))
        has_ai_cmds = bool(getattr(self, '_harness_allowed_cmds', None)) and bool(text)
        can_exec = bool(ok and connected and not waiting)
        self.exec_query_btn.setEnabled(can_exec)
        self.exec_query_btn.setVisible(bool(can_exec or waiting or has_ai_cmds))

    def _set_last_fill_cmd(self, cmd: str):
        self._last_fill_cmd = (cmd or '').strip()
        if hasattr(self, 'cmd_fill_terminal_btn') and self.cmd_fill_terminal_btn is not None:
            self.cmd_fill_terminal_btn.setVisible(bool(self._last_fill_cmd))

    def _generate_linux_query(self):
        if getattr(self, '_query_generating', False):
            return
        from tools.intranet_llm import is_enabled, load_ai_local
        zh = self.language == 'zh'
        if not is_enabled():
            show_warning(self, 'PengTools', '请先在设置中启用内网模型并探测。' if zh else 'Enable intranet model first.')
            return
        prompt = self._cmd_bar_text().strip() or (self.keyword_edit.text().strip() if hasattr(self, 'keyword_edit') else '')
        context = self._linux_query_context()
        if not prompt and not context:
            show_warning(self, 'PengTools', '请输入中文排查意图，或在终端选中一段日志。' if zh else 'Type an intent or select log text.')
            return
        if not prompt:
            prompt = '根据下面日志找出只读查询命令'
        self._query_generating = True
        self.nl_query_btn.setEnabled(False)
        set_button_busy(self.nl_query_btn, True)
        self.nl_query_btn.setText('   生成中…' if zh else '   Generating…')
        self._query_worker = _LinuxQueryWorker(prompt, context, load_ai_local(), self)
        self._query_worker.completed.connect(self._on_linux_query_ok)
        self._query_worker.failed.connect(self._on_linux_query_fail)
        self._query_worker.finished.connect(self._finish_query_generation)
        self._query_worker.start()
        self.status_label.setText('正在生成只读查询…' if zh else 'Generating query…')

    def _finish_query_generation(self):
        self._query_generating = False
        set_button_busy(self.nl_query_btn, False)
        self.nl_query_btn.setText('AI 生成' if self.language == 'zh' else 'NL query')
        self._refresh_linux_query_buttons()

    def _on_linux_query_ok(self, payload):
        self._finish_query_generation()
        zh = self.language == 'zh'
        data = payload if isinstance(payload, dict) else {}
        allowed = list(data.get('allowed') or [])
        rejected = list(data.get('rejected') or [])
        summary = str(data.get('summary') or '')
        self._harness_allowed_cmds = allowed
        lines = []
        if summary:
            lines.append(summary)
        if allowed:
            lines.append('可执行：' if zh else 'Allowed:')
            lines.extend(f'  {cmd}' for cmd in allowed)
        if rejected:
            lines.append('已拒绝：' if zh else 'Rejected:')
            lines.extend(f'  {cmd}  ({reason})' for cmd, reason in rejected)
        preview = '\n'.join(lines) or ('模型没有给出可用查询' if zh else 'No query')
        if allowed:
            self._set_cmd_bar_text(allowed[0])
            show_info(
                self, 'PengTools · 查询',
                preview + ('\n\n第一条已填入命令框，点「执行查询」才会发到服务器。' if zh else '\n\nFirst command filled. Run query to send.'),
            )
        else:
            show_warning(self, 'PengTools · 查询', preview)
        self._refresh_exec_query_button()
        self.status_label.setText('就绪' if zh else 'Ready')

    def _on_linux_query_fail(self, message):
        self._finish_query_generation()
        show_error(self, 'PengTools', str(message or ''))
        self.status_label.setText('就绪' if self.language == 'zh' else 'Ready')

    def _execute_linux_query(self):
        if getattr(self, '_query_wait_term', None):
            return
        from tools.linux_guard import inspect_command
        zh = self.language == 'zh'
        text = self._cmd_bar_text().strip()
        ok, reason = inspect_command(text)
        if not ok:
            show_warning(self, 'PengTools', f'不是只读查询，已拦截：{reason}' if zh else f'Blocked: {reason}')
            return
        if not confirm_action(
            self, 'PengTools · 查询',
            (f'将对当前终端执行下面只读查询：\n{text}' if zh else f'Run read-only query on current terminal:\n{text}'),
            confirm_text='执行查询' if zh else 'Run',
            danger=False,
        ):
            return
        term = self._current_terminal()
        if term is None or not term.shell_alive:
            show_warning(self, 'PengTools', '请先连接服务器' if zh else 'Connect first')
            return
        self._query_wait_term = term
        term.response_received.connect(self._query_response_received)
        term.connection_closed.connect(self._query_connection_closed)
        self._query_wait_timer.start(30000)
        set_button_busy(self.exec_query_btn, True)
        self.exec_query_btn.setText('   等待回显…' if zh else '   Waiting…')
        self.exec_query_btn.setEnabled(False)
        self.status_label.setText('查询已发送，等待终端回显…' if zh else 'Waiting for terminal response…')
        try:
            self._send_cmd_bar(text)
        except Exception as error:
            self._finish_query_wait('发送失败，请查看终端' if zh else 'Send failed; check terminal')
            show_error(self, 'PengTools', str(error))

    def _finish_query_wait(self, message=''):
        term = getattr(self, '_query_wait_term', None)
        self._query_wait_term = None
        self._query_wait_timer.stop()
        if term is not None:
            for signal, slot in ((term.response_received, self._query_response_received),
                                 (term.connection_closed, self._query_connection_closed)):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        set_button_busy(self.exec_query_btn, False)
        self.exec_query_btn.setText('执行查询' if self.language == 'zh' else 'Run query')
        self._refresh_exec_query_button()
        if message:
            self.status_label.setText(message)

    def _query_response_received(self):
        self._finish_query_wait('已收到回显，执行结果以终端为准' if self.language == 'zh' else 'Response received; check terminal for results')

    def _query_connection_closed(self):
        self._finish_query_wait('连接已断开，查询结果未知' if self.language == 'zh' else 'Disconnected; query result unknown')

    def _fill_cmd_bar_from_history(self):
        self._open_cmd_history_dialog()

    def _open_cmd_history_dialog(self):
        dlg = CommandHistoryDialog(self.language, parent=self)
        dlg.insert_requested.connect(self._set_cmd_bar_text)
        dlg.send_requested.connect(lambda c: self._send_cmd_bar(c))
        dlg.exec()

    def _on_service_combo_changed(self, *_):
        path = self.service_combo.currentData()
        if path:
            self.log_path_edit.setText(str(path))
            self._refresh_log_file_combo()
        if hasattr(self, '_refresh_output_context'):
            self._refresh_output_context()

    def _on_log_path_edited(self):
        self._refresh_log_file_combo()

    def _on_log_file_combo_changed(self, *_):
        if self._log_files_loading:
            return
        if hasattr(self, '_refresh_output_context'):
            self._refresh_output_context()

    def _effective_log_path(self) -> str:
        """抓取用的实际文件路径：优先下拉选中的 .log，否则路径框。"""
        if hasattr(self, 'log_file_combo') and self.log_file_combo.count():
            data = self.log_file_combo.currentData()
            if data:
                return str(data).strip()
            # 无 data 时用展示文本里解析不出，退回路径框
            text = self.log_file_combo.currentText().strip()
            if text and text.startswith('/'):
                return text
        return (self.log_path_edit.text() if hasattr(self, 'log_path_edit') else '').strip()

    def _set_log_file_combo_items(self, files: list[dict], *, prefer_path: str = ''):
        if not hasattr(self, 'log_file_combo'):
            return
        self._log_files_loading = True
        self.log_file_combo.blockSignals(True)
        self.log_file_combo.clear()
        prefer = str(prefer_path or '').strip()
        pick = 0
        cur_sid = str((self._current_server() or {}).get('id') or '')
        for i, f in enumerate(files or []):
            name = str(f.get('name') or '')
            path = str(f.get('path') or '')
            mtime = str(f.get('mtime_text') or '')
            size = str(f.get('size_text') or '')
            try:
                size_bytes = max(0, int(f.get('size') or 0))
            except (TypeError, ValueError):
                size_bytes = 0
            if path and size_bytes > 0:
                self._remember_log_file_size(cur_sid, path, size_bytes)
            bits = [name]
            if mtime:
                bits.append(mtime)
            if size and size != '--':
                bits.append(size)
            label = '  ·  '.join(bits)
            self.log_file_combo.addItem(label, path)
            if prefer and path == prefer:
                pick = i
        if not files:
            zh = self.language == 'zh'
            base = (self.log_path_edit.text() or '').strip()
            if base:
                self.log_file_combo.addItem(
                    ('（当前路径，未列出更多日志）' if zh else '(path only)'),
                    base,
                )
            else:
                self.log_file_combo.addItem(
                    ('请先填写日志目录并连接服务器' if zh else 'Set log dir and connect'),
                    '',
                )
        self.log_file_combo.setCurrentIndex(pick)
        self.log_file_combo.blockSignals(False)
        size_combo(self.log_file_combo, fill=True)
        self._log_files_loading = False
        self._refresh_output_context()

    def _refresh_log_file_combo(self):
        """连接后根据日志目录/路径刷新 .log 下拉。"""
        if not hasattr(self, 'log_file_combo'):
            return
        base = (self.log_path_edit.text() or '').strip()
        if not base:
            self._set_log_file_combo_items([])
            return
        if not self._client:
            # 未连接：若像文件名则直接作为唯一项
            name = base.rsplit('/', 1)[-1]
            if '.' in name:
                self._set_log_file_combo_items([{
                    'name': name, 'path': base, 'mtime_text': '', 'size_text': '',
                }], prefer_path=base)
            else:
                self._set_log_file_combo_items([])
            return
        client = self._client
        prefer = self._effective_log_path() if self.log_file_combo.count() else base

        def job():
            return list_remote_log_files(client, base)

        def ok(files):
            self._set_log_file_combo_items(files or [], prefer_path=prefer)
            if not self._running:
                self._update_session_status_label()
            n = len(files or [])
            if n:
                self._console_append(
                    f'[日志文件] 在 {base} 下找到 {n} 个，默认选最新'
                    if self.language == 'zh' else
                    f'[logs] {n} file(s) under {base}'
                )

        def fail(msg):
            # 列目录失败时仍把 base 当作路径
            name = base.rsplit('/', 1)[-1]
            self._set_log_file_combo_items([{
                'name': name or base, 'path': base, 'mtime_text': '', 'size_text': '',
            }], prefer_path=base)
            if not self._running:
                self._update_session_status_label()
            self._console_append(f'[日志文件] {msg}')

        self._run_bg(
            job,
            ok,
            '正在读取日志文件列表…' if self.language == 'zh' else 'Loading log files…',
            on_fail=fail,
        )

    def _refresh_service_combo(self, server: dict | None):
        if not hasattr(self, 'service_combo'):
            return
        self.service_combo.blockSignals(True)
        self.service_combo.clear()
        if not server:
            self.service_combo.blockSignals(False)
            return
        for svc in server_services(server, only_enabled=False):
            name = str(svc.get('name') or '服务').strip() or '服务'
            path = str(svc.get('log_path') or '')
            # 只显示服务名，路径放 tooltip / data
            self.service_combo.addItem(name, path)
            idx = self.service_combo.count() - 1
            if path:
                self.service_combo.setItemData(idx, path, Qt.ItemDataRole.ToolTipRole)
        if self.service_combo.count() == 0:
            p = primary_log_path(server)
            if p:
                self.service_combo.addItem('默认' if self.language == 'zh' else 'Default', p)
        self.service_combo.blockSignals(False)
        size_combo(self.service_combo, fill=True)
        if self.service_combo.count():
            self.service_combo.setCurrentIndex(0)
            self._on_service_combo_changed()

    def _card(self):
        from ui.layout_metrics import SPACING_CARD
        frame = QFrame()
        apply_surface(frame, 'card')
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(SPACING_CARD)
        return frame, layout

    def _setup_ui(self):
        from ui.layout_metrics import SPACING_PAGE
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(SPACING_PAGE)
        self._page_root_layout = root

        self.header_status = QLabel()
        self.header_status.setObjectName('page-context')
        self.cmd_send_btn = QPushButton()
        apply_button(self.cmd_send_btn, 'secondary', compact=True, icon='terminal', icon_size=16)
        self.cmd_send_btn.clicked.connect(self._send_cmd_bar)
        self.disconnect_btn = QPushButton()
        apply_button(self.disconnect_btn, 'secondary', compact=True)
        self.disconnect_btn.clicked.connect(self._disconnect_session)
        self.disconnect_btn.setEnabled(False)
        self.header, self.title_label, self.subtitle_label = make_page_header(
            '日志排查' if self.language == 'zh' else 'Log Investigation',
            'SSH 会话 · 远端目录 · 日志检索与批量导出' if self.language == 'zh' else 'SSH sessions · remote files · log search and batch export',
            icon_role='search',
            primary_button=self.cmd_send_btn,
            trailing=self.header_status,
        )
        self.header_status.setObjectName('status-pill')
        root.addWidget(self.header)

        toolbar, tool_l = make_page_toolbar(divided=True)
        self._log_manual_toolbar = toolbar
        self.connect_btn = QPushButton()
        apply_button(self.connect_btn, 'primary', compact=True, icon='terminal', icon_size=16)
        self.connect_btn.clicked.connect(self._connect_session)
        self.toolbar_export_btn = QPushButton()
        apply_button(self.toolbar_export_btn, 'secondary', compact=True, icon='export', icon_size=16)
        self.toolbar_export_btn.clicked.connect(lambda: self._set_work_mode('export'))
        self.toolbar_server_btn = QPushButton('服务器管理' if self.language == 'zh' else 'Servers')
        apply_button(self.toolbar_server_btn, 'secondary', compact=True, icon='settings', icon_size=15)
        self.toolbar_server_btn.clicked.connect(self._open_server_manage_dialog)
        self.more_btn = QToolButton()
        self.more_btn.setObjectName('responsive-more-btn')
        self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._more_menu = QMenu(self.more_btn)
        self.more_btn.setMenu(self._more_menu)
        self.toolbar_hint = QLabel()
        self.toolbar_hint.setObjectName('field-hint')
        tool_l.addWidget(self.connect_btn)
        tool_l.addWidget(self.disconnect_btn)
        tool_l.addWidget(self.toolbar_export_btn)
        # 左栏分段已能切到多机截取，工具栏不再重复放一个
        self.toolbar_export_btn.hide()
        tool_l.addWidget(self.toolbar_server_btn)
        # 左侧当前主机卡和「更多操作」均已有服务器管理入口，顶栏不再重复占屏
        self.toolbar_server_btn.hide()
        tool_l.addWidget(self.more_btn)
        self.guide_btn = make_guide_button(self._start_guided_tour, self.language, toolbar)
        tool_l.addWidget(self.guide_btn)
        tool_l.addStretch(1)
        tool_l.addWidget(self.toolbar_hint)
        root.addWidget(toolbar)

        if not paramiko_available():
            self.dep_note = QLabel()
            self.dep_note.setObjectName('ops-warning')
            self.dep_note.setWordWrap(True)
            root.addWidget(self.dep_note)
        else:
            self.dep_note = None

        # Main: left ops | right output
        self.main_split = QSplitter(Qt.Orientation.Horizontal)
        self.main_split.setObjectName('ops-main-split')
        self.main_split.setChildrenCollapsible(False)
        self.main_split.setHandleWidth(16)
        self.main_split.setProperty('prismGutter', True)
        self.log_workspaces = QTabWidget()
        self.log_workspaces.addTab(self.main_split, '人工排查')
        # Construct on first use: opening the manual page must not load models/cache.
        self._log_ai_placeholder = QWidget()
        self.log_workspaces.addTab(self._log_ai_placeholder, 'AI 日志与系统排查')
        self.log_workspaces.currentChanged.connect(self._open_log_analysis)
        root.addWidget(self.log_workspaces, 1)

        # ========== LEFT（可拖动变宽；内部可横向滚动避免截断）==========
        from PyQt6.QtWidgets import QScrollArea, QSizePolicy
        left_scroll = QScrollArea()
        left_scroll.setObjectName('ops-left-scroll')
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        left_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        left_scroll.setMinimumWidth(356)
        self._left_scroll = left_scroll
        # 不设 MaximumWidth，交给 splitter 左右拖
        left_scroll.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        left_scroll_host = QWidget()
        left_scroll_host.setObjectName('ops-left-panel')
        left_scroll_host.setMinimumWidth(0)
        left_root = QVBoxLayout(left_scroll_host)
        left_root.setContentsMargins(4, 0, 8, 0)
        left_root.setSpacing(8)
        left_scroll.setWidget(left_scroll_host)

        mode_row = QHBoxLayout()
        # 分段切换：多机截取 | 单机会话（选中态由 QSS :checked 表达，不再靠按钮层级区分）
        self.mode_seg = QFrame()
        self.mode_seg.setObjectName('ops-mode-seg')
        seg_l = QHBoxLayout(self.mode_seg)
        seg_l.setContentsMargins(3, 3, 3, 3)
        seg_l.setSpacing(2)
        self.mode_session_btn = QPushButton()
        self.mode_export_btn = QPushButton()
        for btn in (self.mode_export_btn, self.mode_session_btn):
            btn.setObjectName('ops-mode-tab')
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            seg_l.addWidget(btn, 1)
        self.mode_session_btn.setChecked(True)
        self.mode_session_btn.clicked.connect(lambda: self._set_work_mode('session'))
        self.mode_export_btn.clicked.connect(lambda: self._set_work_mode('export'))
        mode_row.addWidget(self.mode_seg, 1)
        self.settings_btn = QPushButton()
        apply_button(self.settings_btn, 'ghost', compact=True, icon='settings', icon_size=16)
        self.settings_btn.clicked.connect(self._open_log_settings)
        self.settings_btn.hide()  # 设置改入页工具栏「更多操作」
        mode_row.addStretch(1)
        left_root.addLayout(mode_row)

        # —— 当前主机（管理走弹框，不在模块内展开）——
        left, left_l = self._card()
        left.setObjectName('ops-server-card')
        self.server_card = left
        left_l.setSpacing(8)
        pick_row = QHBoxLayout()
        self.server_title = QLabel()
        self.server_title.setObjectName('section-title')
        pick_row.addWidget(self.server_title)
        self.server_combo = QComboBox()
        size_combo(self.server_combo, fill=True)
        self.server_combo.currentIndexChanged.connect(self._on_server_combo_changed)
        self.server_combo.setMinimumWidth(0)
        pick_row.addStretch(1)
        self.server_toggle_btn = QPushButton()  # 兼容旧名：现为「管理」弹框
        apply_button(self.server_toggle_btn, 'secondary', compact=True)
        self.server_toggle_btn.setCheckable(False)
        self.server_toggle_btn.clicked.connect(self._open_server_manage_dialog)
        pick_row.addWidget(self.server_toggle_btn)
        left_l.addLayout(pick_row)
        left_l.addWidget(self.server_combo)
        self.session_status = QLabel()
        self.session_status.setObjectName('status-pill')
        self.session_status.setWordWrap(False)
        left_l.addWidget(self.session_status)

        # 兼容旧代码引用的隐藏控件（不再展开占用左侧）
        self.server_list_body = QWidget()
        self.server_list_body.hide()
        self.category_filter = QComboBox()
        self.category_filter.hide()
        self.manage_cat_btn = QPushButton()
        self.manage_cat_btn.hide()
        self.add_btn = QPushButton()
        self.add_btn.hide()
        self.edit_btn = QPushButton()
        self.edit_btn.hide()
        self.test_btn = QPushButton()
        self.test_btn.hide()
        self.del_btn = QPushButton()
        self.del_btn.hide()
        self.server_list = QListWidget()
        self.server_list.hide()
        left_root.addWidget(left)

        # —— 抓取日志（主区域，默认展开）——
        self.session_ops, sess_l = self._card()
        self.session_ops.setObjectName('ops-capture-card')
        sess_l.setSpacing(4)
        self.quick_title = QLabel()
        self.quick_title.setObjectName('section-title')
        sess_l.addWidget(self.quick_title)
        form = QFormLayout()
        apply_form(form)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        self.service_combo = QComboBox()
        size_combo(self.service_combo, fill=True)
        self.service_combo.currentIndexChanged.connect(self._on_service_combo_changed)
        # 可绑目录：路径框 + 刷新日志列表
        path_wrap = QWidget()
        path_l = QHBoxLayout(path_wrap)
        path_l.setContentsMargins(0, 0, 0, 0)
        path_l.setSpacing(4)
        self.log_path_edit = QLineEdit()
        size_line(self.log_path_edit, 'std')
        self.log_path_edit.setMinimumWidth(0)
        self.log_path_edit.editingFinished.connect(self._on_log_path_edited)
        self.refresh_logs_btn = QPushButton()
        apply_button(self.refresh_logs_btn, 'ghost', compact=True, icon='refresh', icon_size=16)
        self.refresh_logs_btn.clicked.connect(self._refresh_log_file_combo)
        path_l.addWidget(self.log_path_edit, 1)
        path_l.addWidget(self.refresh_logs_btn)
        # 目录下的 .log 文件下拉（按日期新→旧）
        self.log_file_combo = QComboBox()
        size_combo(self.log_file_combo, fill=True)
        self.log_file_combo.currentIndexChanged.connect(self._on_log_file_combo_changed)
        self.keyword_edit = QLineEdit()
        size_line(self.keyword_edit, 'std')
        self.keyword_edit.returnPressed.connect(self._run_grep_on_session)
        self.keyword_edit.textChanged.connect(self._sync_keyword_to_export)
        # 兼容旧字段：隐藏，解析统一走 keyword_edit
        self.extra_edit = QPlainTextEdit()
        self.extra_edit.hide()
        # 会话区可直接调上下文行数（与设置同步）
        self.context_spin = CompactStepper(0, 200, 20)
        self.context_spin.setToolTip('命中行上下各保留多少行')
        self.case_check = QCheckBox()
        self.case_check.hide()
        self.tail_spin = CompactStepper(20, 5000, 100)
        self.tail_spin.hide()
        self._form_labels = {}
        self._log_files_loading = False
        for key, w in (
            ('service', self.service_combo),
            ('log_path', path_wrap),
            ('log_file', self.log_file_combo),
            ('keyword', self.keyword_edit),
            ('context', self.context_spin),
        ):
            lab = QLabel()
            self._form_labels[key] = lab
            form.addRow(lab, w)
        sess_l.addLayout(form)
        qbtn = QHBoxLayout()
        qbtn.setSpacing(6)
        self.tail_btn = QPushButton()
        apply_button(self.tail_btn, 'secondary', compact=True)
        self.tail_btn.clicked.connect(self._run_tail_on_session)
        self.run_grep_btn = QPushButton()
        apply_button(self.run_grep_btn, 'secondary', compact=True)
        self.run_grep_btn.clicked.connect(self._run_grep_on_session)
        self.preview_btn = QPushButton()
        apply_button(self.preview_btn, 'ghost', compact=True)
        self.preview_btn.clicked.connect(self._preview_on_console)
        self.session_export_btn = QPushButton()
        apply_button(self.session_export_btn, 'secondary', compact=True, icon='export', icon_size=16)
        self.session_export_btn.clicked.connect(self._export_current_session)
        # 一行紧凑工具条：不再整行等比撑大成巨型按钮
        from PyQt6.QtWidgets import QSizePolicy as _SP
        for b in (self.run_grep_btn, self.tail_btn, self.preview_btn, self.session_export_btn):
            b.setObjectName('ops-compact-btn')
            b.setFixedHeight(26)
            b.setSizePolicy(_SP.Policy.Maximum, _SP.Policy.Fixed)
            qbtn.addWidget(b, 0)
        self.run_grep_btn.setProperty('primaryCompact', True)
        qbtn.addStretch(1)
        sess_l.addLayout(qbtn)
        # 单机截取 / 导出等待进度条（默认隐藏，执行「截取」或「导出」时展开）
        self.session_capture_box = QFrame()
        apply_surface(self.session_capture_box, 'muted')
        sc_l = QVBoxLayout(self.session_capture_box)
        sc_l.setContentsMargins(8, 6, 8, 6)
        sc_l.setSpacing(4)
        sc_top = QHBoxLayout()
        sc_top.setContentsMargins(0, 0, 0, 0)
        sc_top.setSpacing(6)
        self.session_capture_label = QLabel()
        self.session_capture_label.setObjectName('small-label')
        self.session_capture_label.setMinimumWidth(0)
        self.session_capture_label.setWordWrap(True)
        sc_top.addWidget(self.session_capture_label, 1)
        self.session_capture_action_btn = QPushButton('取消' if self.language == 'zh' else 'Cancel')
        apply_button(self.session_capture_action_btn, 'ghost', compact=True)
        self.session_capture_action_btn.setFixedHeight(22)
        self.session_capture_action_btn.clicked.connect(self._on_session_capture_action)
        sc_top.addWidget(self.session_capture_action_btn, 0)
        sc_l.addLayout(sc_top)
        self.session_capture_bar = QProgressBar()
        self.session_capture_bar.setFixedHeight(7)
        self.session_capture_bar.setTextVisible(False)
        self.session_capture_bar.setRange(0, 0)
        sc_l.addWidget(self.session_capture_bar)
        self.session_capture_box.hide()
        sess_l.addWidget(self.session_capture_box)
        self.stream_note = QLabel()
        self.stream_note.setObjectName('field-hint')
        self.stream_note.setWordWrap(True)
        self.stream_note.hide()
        left_root.addWidget(self.session_ops)

        # —— 远端目录（默认展示；窄栏适配：路径单独一行 + 两列表）——
        self.remote_ops, mid_l = self._card()
        self.remote_ops.setObjectName('ops-remote-card')
        mid_l.setSpacing(4)
        remote_head = QHBoxLayout()
        self.remote_title = QLabel()
        self.remote_title.setObjectName('section-title')
        remote_head.addWidget(self.remote_title, 1)
        self.remote_toggle_btn = QPushButton()
        apply_button(self.remote_toggle_btn, 'ghost', compact=True)
        self.remote_toggle_btn.setCheckable(True)
        self.remote_toggle_btn.setChecked(True)
        self.remote_toggle_btn.toggled.connect(self._toggle_remote_browser)
        remote_head.addWidget(self.remote_toggle_btn)
        mid_l.addLayout(remote_head)
        self.remote_body = QWidget()
        rb = QVBoxLayout(self.remote_body)
        rb.setContentsMargins(0, 0, 0, 0)
        rb.setSpacing(4)
        # 路径独占一行，避免与按钮抢宽（不用 path 角色的 200px 下限）
        from PyQt6.QtWidgets import QSizePolicy
        from ui.field_metrics import size_field_height
        self.path_edit = QLineEdit()
        size_field_height(self.path_edit)
        self.path_edit.setMinimumWidth(0)
        self.path_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.path_edit.setPlaceholderText('当前目录路径')
        self.path_edit.returnPressed.connect(self._remote_goto_path)
        rb.addWidget(self.path_edit)
        path_row = QHBoxLayout()
        path_row.setSpacing(4)
        self.path_up_btn = QPushButton()
        apply_button(self.path_up_btn, 'ghost', compact=True)
        self.path_up_btn.setObjectName('remote-up-btn')
        self.path_up_btn.clicked.connect(self._remote_go_up)
        self.path_go_btn = QPushButton()
        apply_button(self.path_go_btn, 'secondary', compact=True)
        self.path_go_btn.setObjectName('remote-go-btn')
        self.path_go_btn.clicked.connect(self._remote_goto_path)
        self.path_refresh_btn = QPushButton()
        apply_button(self.path_refresh_btn, 'ghost', compact=True, icon='refresh', icon_size=16)
        self.path_refresh_btn.setObjectName('remote-refresh-btn')
        self.path_refresh_btn.clicked.connect(self._refresh_remote_dir)
        self.download_btn = QPushButton()
        apply_button(self.download_btn, 'secondary', compact=True)
        self.download_btn.setObjectName('remote-download-btn')
        self.download_btn.clicked.connect(self._download_selected_remote)
        self.use_path_btn = QPushButton()
        apply_button(self.use_path_btn, 'secondary', compact=True)
        self.use_path_btn.setObjectName('remote-use-btn')
        self.use_path_btn.clicked.connect(self._use_selected_as_log_path)
        # 一行紧凑工具按钮：↑ 上级 / ↻ / 打开 / ↓ 下载 / ✓ 选用（不再铺满整行）
        for b in (
            self.path_up_btn, self.path_refresh_btn, self.path_go_btn,
            self.download_btn, self.use_path_btn,
        ):
            b.setObjectName('ops-compact-btn')
            b.setFixedHeight(26)
            if b is self.path_refresh_btn:
                b.setProperty('iconSquare', True)
                b.setFixedWidth(28)
            else:
                b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            path_row.addWidget(b, 0)
        path_row.addStretch(1)
        rb.addLayout(path_row)
        self.remote_tree = QTreeWidget()
        self.remote_tree.setObjectName('ops-remote-tree')
        # 对齐需求管理文件库：名称(+图标) / 类型 / 大小 / 修改时间
        self.remote_tree.setColumnCount(4)
        self.remote_tree.setHeaderLabels(['名称', '类型', '大小', '修改时间'])
        self.remote_tree.setAlternatingRowColors(True)
        self.remote_tree.setRootIsDecorated(False)
        self.remote_tree.setItemsExpandable(False)
        self.remote_tree.setIndentation(8)
        self.remote_tree.setUniformRowHeights(True)
        self.remote_tree.setIconSize(QSize(18, 18))
        self.remote_tree.setMinimumHeight(240)
        # 内容过宽可横向滚动；每列可拖拽改宽
        self.remote_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.remote_tree.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.remote_tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.remote_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.remote_tree.setWordWrap(False)
        self.remote_tree.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.remote_tree.itemDoubleClicked.connect(self._remote_item_activated)
        self.remote_tree.itemClicked.connect(self._remote_item_clicked)
        self.remote_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.remote_tree.customContextMenuRequested.connect(self._remote_tree_menu)
        hdr = self.remote_tree.header()
        try:
            from ui.design_system import apply_list_header
            apply_list_header(hdr)
        except Exception:
            pass
        hdr.setStretchLastSection(False)
        hdr.setSectionsMovable(False)
        hdr.setMinimumSectionSize(48)
        # 名称列自动填充窗口放大后的剩余空间；元数据列仍可左右拖动。
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 4):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        self.remote_tree.setColumnWidth(0, 160)
        self.remote_tree.setColumnWidth(1, 80)
        self.remote_tree.setColumnWidth(2, 72)
        self.remote_tree.setColumnWidth(3, 120)
        rb.addWidget(self.remote_tree, 1)
        # 远端文件下载实时进度条（百分比、已下载/总大小、速率、剩余时间与一键取消）
        self.download_progress_box = QFrame()
        apply_surface(self.download_progress_box, 'muted')
        dl_l = QVBoxLayout(self.download_progress_box)
        dl_l.setContentsMargins(8, 6, 8, 6)
        dl_l.setSpacing(4)
        dl_top = QHBoxLayout()
        dl_top.setContentsMargins(0, 0, 0, 0)
        dl_top.setSpacing(6)
        self.download_title_label = QLabel()
        self.download_title_label.setObjectName('small-label')
        self.download_title_label.setWordWrap(False)
        self.download_title_label.setMinimumWidth(0)
        self.download_title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        dl_top.addWidget(self.download_title_label, 1)
        self.download_pct_label = QLabel()
        self.download_pct_label.setObjectName('small-label')
        dl_top.addWidget(self.download_pct_label, 0)
        self.download_action_btn = QPushButton('取消' if self.language == 'zh' else 'Cancel')
        apply_button(self.download_action_btn, 'ghost', compact=True)
        self.download_action_btn.setFixedHeight(22)
        self.download_action_btn.clicked.connect(self._on_download_action_clicked)
        dl_top.addWidget(self.download_action_btn, 0)
        self.download_close_btn = QPushButton('×')
        apply_button(self.download_close_btn, 'ghost', compact=True)
        self.download_close_btn.setFixedSize(22, 22)
        self.download_close_btn.setToolTip('收起进度条' if self.language == 'zh' else 'Dismiss')
        self.download_close_btn.clicked.connect(self.download_progress_box.hide)
        self.download_close_btn.hide()
        dl_top.addWidget(self.download_close_btn, 0)
        dl_l.addLayout(dl_top)
        self.download_progress_bar = QProgressBar()
        self.download_progress_bar.setFixedHeight(8)
        self.download_progress_bar.setTextVisible(False)
        self.download_progress_bar.setRange(0, 100)
        dl_l.addWidget(self.download_progress_bar)
        self.download_meta_label = QLabel()
        self.download_meta_label.setObjectName('field-hint')
        self.download_meta_label.setWordWrap(True)
        dl_l.addWidget(self.download_meta_label)
        self.download_progress_box.hide()
        rb.addWidget(self.download_progress_box)
        self.remote_hint = QLabel()
        self.remote_hint.setObjectName('field-hint')
        self.remote_hint.setWordWrap(True)
        rb.addWidget(self.remote_hint)
        mid_l.addWidget(self.remote_body, 1)
        left_root.addWidget(self.remote_ops, 1)

        # —— 批量导出：目标树 + 关键字/目录 ——
        self.export_ops, el_l = self._card()
        self.export_ops.setObjectName('ops-export-card')
        el_l.setSpacing(4)
        self.export_server_title = QLabel()
        self.export_server_title.setObjectName('section-title')
        el_l.addWidget(self.export_server_title)
        erow = QGridLayout()
        self.select_all_btn = QPushButton()
        apply_button(self.select_all_btn, 'ghost', compact=True)
        self.select_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        self.select_none_btn = QPushButton()
        apply_button(self.select_none_btn, 'ghost', compact=True)
        self.select_none_btn.clicked.connect(lambda: self._set_all_checked(False))
        erow.addWidget(self.select_all_btn, 0, 0)
        erow.addWidget(self.select_none_btn, 0, 1)
        self.export_selected_label = QLabel()
        self.export_selected_label.setObjectName('field-hint')
        erow.addWidget(self.export_selected_label, 0, 2)
        erow.setColumnStretch(2, 1)
        self.export_btn = QPushButton()
        apply_button(self.export_btn, 'primary', compact=False, icon='export', icon_size=16)
        # 截取条里按文字定宽，不被栅格拉伸
        self.export_btn.setSizePolicy(QSizePolicy.Policy.Maximum, self.export_btn.sizePolicy().verticalPolicy())
        self.export_btn.clicked.connect(self._start_export)
        el_l.addLayout(erow)
        self.export_server_list = QTreeWidget()
        self.export_server_list.setObjectName('ops-export-tree')
        self.export_server_list.setColumnCount(3)
        self.export_server_list.setHeaderLabels(['服务器 / 服务', '地址 / 日志路径', '指定文件'])
        self.export_server_list.setHeaderHidden(False)
        self.export_server_list.setRootIsDecorated(True)
        self.export_server_list.setUniformRowHeights(False)
        self.export_server_list.setWordWrap(True)
        self.export_server_list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.export_server_list.setAlternatingRowColors(True)
        self.export_server_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.export_server_list.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.export_server_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.export_server_list.itemChanged.connect(self._on_export_tree_item_changed)
        self.export_server_list.itemChanged.connect(self._refresh_export_selection)
        self.export_server_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.export_server_list.customContextMenuRequested.connect(self._on_export_tree_context_menu)
        exp_hdr = self.export_server_list.header()
        try:
            from ui.design_system import apply_list_header
            apply_list_header(exp_hdr)
        except Exception:
            pass
        exp_hdr.setStretchLastSection(False)
        exp_hdr.setMinimumSectionSize(72)
        # 路径列拉满剩余宽度；名称/指定文件可拖宽，避免路径被挤成半截
        exp_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        exp_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        exp_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.export_server_list.setColumnWidth(0, 180)
        self.export_server_list.setColumnWidth(2, 140)
        try:
            from ui.selection_delegate import WrappingSelectDelegate
            self._export_tree_delegate = WrappingSelectDelegate(self.export_server_list, max_lines=3)
            self.export_server_list.setItemDelegate(self._export_tree_delegate)
        except Exception:
            pass
        el_l.addWidget(self.export_server_list, 1)
        left_root.addWidget(self.export_ops, 1)

        # 兼容旧引用：规则卡保留为隐藏空壳，控件移到右侧「截取条」
        self.export_rules = QFrame()
        self.export_rules.setObjectName('ops-export-rules-card')
        self.export_rules.hide()
        self.export_rule_title = QLabel()
        self.export_rule_title.hide()
        self.export_keyword = QLineEdit()
        size_line(self.export_keyword, 'std')
        self.export_keyword.setMinimumWidth(220)
        self.export_keyword.returnPressed.connect(self._start_export)
        self.export_extra = QPlainTextEdit()
        self.export_extra.hide()
        # 已废弃「统一路径」：隐藏保留，避免旧代码引用报错
        self.export_log_path = QLineEdit()
        self.export_log_path.hide()
        self.export_dir_edit = QLineEdit()
        size_line(self.export_dir_edit, 'std')
        self.export_dir_edit.setMinimumWidth(0)
        browse = QPushButton()
        apply_button(browse, 'ghost', compact=True, icon='folder-open', icon_size=16)
        browse.clicked.connect(self._browse_export_dir)
        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.addWidget(self.export_dir_edit, 1)
        dir_row.addWidget(browse)
        dir_host = QWidget()
        dir_host.setLayout(dir_row)
        # 上下文字数（与会话区/设置同步）
        self.export_context = CompactStepper(0, 200, 20)
        self.export_context.setToolTip('命中行上下各保留多少行')
        self.workers_spin = CompactStepper(1, 16, 4)
        self.workers_spin.hide()
        self.timeout_spin = CompactStepper(5, 600, 60)
        self.timeout_spin.hide()
        self.export_case = QCheckBox()
        self.export_case.hide()
        self._export_labels = {key: QLabel() for key in ('keyword', 'context', 'export_dir')}
        for lab in self._export_labels.values():
            lab.setObjectName('small-label')
        self._export_dir_host = dir_host
        exp_hint = QLabel()
        exp_hint.setObjectName('field-hint')
        exp_hint.setWordWrap(True)
        self.export_path_hint = exp_hint

        self.main_split.addWidget(left_scroll)

        # ========== RIGHT ==========
        right_host = QWidget()
        right_host.setObjectName('ops-right-panel')
        right_l = QVBoxLayout(right_host)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(8)
        # 会话模式：命令栏 + 终端；多机截取模式：截取条 + 结果/预览（二选一，互不挤占）
        self.session_workspace = QWidget()
        self.session_workspace.setObjectName('ops-session-workspace')
        session_l = QVBoxLayout(self.session_workspace)
        session_l.setContentsMargins(0, 0, 0, 0)
        session_l.setSpacing(8)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(10, 5, 10, 5)
        top_bar.setSpacing(6)
        self.console_title = QLabel()
        self.console_title.setObjectName('section-title')
        self.console_title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        top_bar.addWidget(self.console_title, 1)
        self.output_context_label = QLabel()
        self.output_context_label.setObjectName('small-label')
        self.output_context_label.setMaximumWidth(320)
        self.output_context_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        top_bar.addWidget(self.output_context_label)
        self.focus_term_btn = QPushButton()
        apply_button(self.focus_term_btn, 'ghost', compact=True)
        self.focus_term_btn.setObjectName('terminal-focus-btn')
        self.focus_term_btn.clicked.connect(self._focus_current_terminal)
        self.clear_console_btn = QPushButton()
        apply_button(self.clear_console_btn, 'ghost', compact=True)
        self.clear_console_btn.setObjectName('terminal-clear-btn')
        self.clear_console_btn.clicked.connect(
            lambda: self._current_terminal() and self._current_terminal().clear()
        )
        self.new_term_btn = QPushButton()
        apply_button(self.new_term_btn, 'ghost', compact=True)
        self.new_term_btn.setObjectName('terminal-new-btn')
        self.new_term_btn.clicked.connect(self._add_term_tab)
        top_bar.addWidget(self.focus_term_btn)
        top_bar.addWidget(self.clear_console_btn)
        top_bar.addWidget(self.new_term_btn)
        terminal_header = QFrame()
        terminal_header.setObjectName('ops-terminal-header')
        terminal_header.setLayout(top_bar)
        session_l.addWidget(terminal_header)

        # SSH Terminal Island: 外壳 TERM_CHROME + TERM_BORDER
        self.term_shell = QFrame()
        self.term_shell.setObjectName('ops-term-shell')
        term_shell_l = QVBoxLayout(self.term_shell)
        term_shell_l.setContentsMargins(8, 8, 8, 8)
        term_shell_l.setSpacing(4)
        term_island_bar = QHBoxLayout()
        term_island_bar.setContentsMargins(4, 0, 4, 2)
        term_island_bar.setSpacing(6)
        self.term_status_dot = QLabel('●')
        self.term_status_dot.setObjectName('ops-term-status-dot')
        self.term_status_dot.setProperty('termConnected', False)
        self.term_session_info = QLabel('SSH 会话 · 未连接')
        self.term_session_info.setObjectName('ops-term-session-info')
        term_island_bar.addWidget(self.term_status_dot)
        term_island_bar.addWidget(self.term_session_info)
        term_island_bar.addStretch(1)
        term_shell_l.addLayout(term_island_bar)
        self.term_tabs = QTabWidget()
        self.term_tabs.setObjectName('ops-term-tabs')
        self.term_tabs.setTabsClosable(True)
        self.term_tabs.setDocumentMode(True)
        self.term_tabs.tabCloseRequested.connect(self._close_term_tab)
        self.term_tabs.currentChanged.connect(self._on_term_tab_changed)
        self._term_sessions: list[dict] = []
        self._last_fill_cmd = ''
        self.terminal = self._create_terminal_tab('会话 1 · 未连接')
        term_shell_l.addWidget(self.term_tabs, 1)
        session_l.addWidget(self.term_shell, 1)

        # 命令栏独立置于终端下方浅色卡片中，避免深色背景导致次级按钮文字不可辨认
        self.cmd_bar = QFrame()
        self.cmd_bar.setObjectName('ops-cmd-bar')
        cmd_row = QHBoxLayout(self.cmd_bar)
        cmd_row.setContentsMargins(10, 8, 10, 8)
        cmd_row.setSpacing(8)
        self.cmd_input = QLineEdit()
        self.cmd_input.setObjectName('ops-cmd-input')
        size_line(self.cmd_input, 'compact')
        self.cmd_input.setClearButtonEnabled(True)
        self.cmd_input.setPlaceholderText('输入 Linux 命令回车执行，或输入中文点「AI 生成」…')
        self.cmd_input.returnPressed.connect(self._send_cmd_bar)
        # 兼容旧名
        self.cmd_history_combo = QComboBox()
        self.cmd_history_combo.hide()
        self.cmd_send_bottom_btn = QPushButton()
        apply_button(self.cmd_send_bottom_btn, 'primary', compact=True, icon='terminal', icon_size=14)
        self.cmd_send_bottom_btn.clicked.connect(self._send_cmd_bar)
        self.cmd_fill_terminal_btn = QPushButton()
        apply_button(self.cmd_fill_terminal_btn, 'secondary', compact=True)
        self.cmd_fill_terminal_btn.clicked.connect(self._fill_terminal_from_last_cmd)
        self.cmd_fill_terminal_btn.hide()
        self.cmd_fill_btn = QPushButton()  # 「历史」
        apply_button(self.cmd_fill_btn, 'secondary', compact=True)
        self.cmd_fill_btn.clicked.connect(self._open_cmd_history_dialog)
        self.nl_query_btn = QPushButton()
        apply_button(self.nl_query_btn, 'fold', compact=True, icon='workbench', icon_size=14)
        self.nl_query_btn.clicked.connect(self._generate_linux_query)
        self._query_wait_term = None
        self._query_wait_timer = QTimer(self)
        self._query_wait_timer.setSingleShot(True)
        self._query_wait_timer.timeout.connect(lambda: self._finish_query_wait(
            '30秒未收到回显，请检查终端；未自动重试' if self.language == 'zh' else 'No response in 30s; check terminal. Not retried.'))
        self.exec_query_btn = QPushButton()
        apply_button(self.exec_query_btn, 'secondary', compact=True)
        self.exec_query_btn.clicked.connect(self._execute_linux_query)
        self.exec_query_btn.setEnabled(False)
        self.exec_query_btn.hide()
        self.cmd_input.textChanged.connect(self._refresh_exec_query_button)
        cmd_row.addWidget(self.cmd_input, 1)
        cmd_row.addWidget(self.nl_query_btn)
        cmd_row.addWidget(self.exec_query_btn)
        cmd_row.addWidget(self.cmd_fill_terminal_btn)
        cmd_row.addWidget(self.cmd_fill_btn)
        cmd_row.addWidget(self.cmd_send_bottom_btn)
        session_l.addWidget(self.cmd_bar)
        self._reload_cmd_history()
        self._rebuild_more_menu()
        self._refresh_header_session_status()

        self.term_hint = QLabel()
        self.term_hint.setObjectName('field-hint')
        self.term_hint.setWordWrap(True)
        self.term_hint.hide()
        session_l.addWidget(self.term_hint)
        right_l.addWidget(self.session_workspace, 1)

        # ── 多机截取工作区 ──
        self.capture_workspace = QWidget()
        self.capture_workspace.setObjectName('ops-capture-workspace')
        capture_l = QVBoxLayout(self.capture_workspace)
        capture_l.setContentsMargins(0, 0, 0, 0)
        capture_l.setSpacing(8)
        bar_card, bar_l = self._card()
        bar_card.setObjectName('ops-capture-bar')
        bar_grid = QGridLayout()
        bar_grid.setHorizontalSpacing(10)
        bar_grid.setVerticalSpacing(4)
        bar_grid.addWidget(self._export_labels['keyword'], 0, 0)
        bar_grid.addWidget(self._export_labels['context'], 0, 1)
        bar_grid.addWidget(self._export_labels['export_dir'], 0, 2)
        bar_grid.addWidget(self.export_keyword, 1, 0)
        bar_grid.addWidget(self.export_context, 1, 1)
        bar_grid.addWidget(self._export_dir_host, 1, 2)
        bar_grid.addWidget(self.export_btn, 1, 3)
        bar_grid.setColumnStretch(0, 3)
        bar_grid.setColumnStretch(2, 2)
        bar_l.addLayout(bar_grid)
        # 排障速查预设条：保存常用服务器组+日志路径+上下文，粘贴单号/TraceId 回车即刻捞日志
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        self.preset_lbl = QLabel('排障预设:' if self.language == 'zh' else 'Preset:')
        self.preset_lbl.setObjectName('small-label')
        preset_row.addWidget(self.preset_lbl)
        self.preset_combo = QComboBox()
        size_pick_combo(self.preset_combo, 180)
        self.preset_combo.currentIndexChanged.connect(self._on_log_preset_selected)
        preset_row.addWidget(self.preset_combo)
        self.save_preset_btn = QPushButton('存为预设' if self.language == 'zh' else 'Save preset')
        apply_button(self.save_preset_btn, 'secondary', compact=True)
        self.save_preset_btn.setFixedHeight(24)
        self.save_preset_btn.setToolTip('将左侧当前勾选的服务器服务与上下文行数保存为常用单号排障预设')
        self.save_preset_btn.clicked.connect(self._save_current_as_log_preset)
        preset_row.addWidget(self.save_preset_btn)
        self.del_preset_btn = QPushButton('删除预设' if self.language == 'zh' else 'Delete')
        apply_button(self.del_preset_btn, 'ghost', compact=True)
        self.del_preset_btn.setFixedHeight(24)
        self.del_preset_btn.clicked.connect(self._delete_selected_log_preset)
        preset_row.addWidget(self.del_preset_btn)
        preset_row.addStretch(1)
        bar_l.addLayout(preset_row)
        # 常用异常关键字快捷芯片（一键填入/追加，生产快速排障少敲字）
        quick_kw_row = QHBoxLayout()
        quick_kw_row.setSpacing(6)
        quick_kw_lbl = QLabel('快捷关键字:' if self.language == 'zh' else 'Quick:')
        quick_kw_lbl.setObjectName('small-label')
        quick_kw_row.addWidget(quick_kw_lbl)
        self._quick_kw_buttons: list[QPushButton] = []
        for term in ('ERROR', 'Exception', 'Timeout', 'OutOfMemory', 'Deadlock', '500'):
            chip = QPushButton(term)
            apply_button(chip, 'ghost', compact=True)
            chip.setFixedHeight(24)
            chip.setToolTip(f'点击添加关键字「{term}」' if self.language == 'zh' else f'Add keyword "{term}"')
            chip.clicked.connect(lambda _=False, t=term: self._append_quick_keyword(t))
            quick_kw_row.addWidget(chip)
            self._quick_kw_buttons.append(chip)
        quick_kw_row.addStretch(1)
        bar_l.addLayout(quick_kw_row)
        bar_l.addWidget(self.export_path_hint)
        capture_l.addWidget(bar_card)

        result_card, er_l = self._card()
        result_card.setObjectName('ops-result-card')
        self.result_panel = result_card
        rtop = QHBoxLayout()
        self.result_title = QLabel()
        self.result_title.setObjectName('section-title')
        rtop.addWidget(self.result_title)
        self.status_label = QLabel()
        self.status_label.setObjectName('small-label')
        rtop.addWidget(self.status_label, 1)
        self.send_to_ai_btn = QPushButton('✨ 送 AI 分析' if self.language == 'zh' else '✨ Send to AI')
        apply_button(self.send_to_ai_btn, 'primary', compact=True)
        self.send_to_ai_btn.setEnabled(False)
        self.send_to_ai_btn.setToolTip(
            '将本次导出的多机日志文件一键导入「AI 日志与系统排查」聚合分析'
            if self.language == 'zh' else
            'Send exported log files directly to AI Log Analysis'
        )
        self.send_to_ai_btn.clicked.connect(lambda: self._send_exports_to_ai())
        rtop.addWidget(self.send_to_ai_btn)
        self.open_dir_btn = QPushButton()
        apply_button(self.open_dir_btn, 'secondary', compact=True, icon='folder-open', icon_size=16)
        self.open_dir_btn.clicked.connect(self._open_export_dir)
        rtop.addWidget(self.open_dir_btn)
        er_l.addLayout(rtop)
        # 多机并行截取进度条（等待态滚动 + 完成后按已完成目标数推进百分比 + 一键取消）
        self.batch_progress_box = QFrame()
        apply_surface(self.batch_progress_box, 'muted')
        bp_l = QVBoxLayout(self.batch_progress_box)
        bp_l.setContentsMargins(10, 6, 10, 6)
        bp_l.setSpacing(4)
        bp_top = QHBoxLayout()
        bp_top.setContentsMargins(0, 0, 0, 0)
        bp_top.setSpacing(8)
        self.batch_progress_label = QLabel()
        self.batch_progress_label.setObjectName('small-label')
        self.batch_progress_label.setMinimumWidth(0)
        self.batch_progress_label.setWordWrap(True)
        bp_top.addWidget(self.batch_progress_label, 1)
        self.batch_pct_label = QLabel()
        self.batch_pct_label.setObjectName('small-label')
        bp_top.addWidget(self.batch_pct_label, 0)
        self.batch_cancel_btn = QPushButton('取消截取' if self.language == 'zh' else 'Cancel')
        apply_button(self.batch_cancel_btn, 'ghost', compact=True)
        self.batch_cancel_btn.setFixedHeight(22)
        self.batch_cancel_btn.clicked.connect(self._cancel_export)
        bp_top.addWidget(self.batch_cancel_btn, 0)
        bp_l.addLayout(bp_top)
        self.batch_progress_bar = QProgressBar()
        self.batch_progress_bar.setFixedHeight(8)
        self.batch_progress_bar.setTextVisible(False)
        self.batch_progress_bar.setRange(0, 100)
        bp_l.addWidget(self.batch_progress_bar)
        self.batch_progress_box.hide()
        er_l.addWidget(self.batch_progress_box)
        self.result_table = QTableWidget(0, 6)
        apply_table(self.result_table)
        self.result_table.setMinimumHeight(120)
        self.result_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.result_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        try:
            from ui.design_system import apply_list_header
            apply_list_header(self.result_table.horizontalHeader())
        except Exception:
            pass
        self.result_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.result_table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.result_table.doubleClicked.connect(self._open_selected_result)
        self.result_table.currentCellChanged.connect(lambda row, *_: self._preview_result_row(row))
        self._result_rows: dict[str, int] = {}
        self._capture_terms: list[str] = []

        preview_host = QFrame()
        preview_host.setObjectName('ops-capture-preview-host')
        preview_l = QVBoxLayout(preview_host)
        preview_l.setContentsMargins(0, 0, 0, 0)
        preview_l.setSpacing(6)
        preview_head = QHBoxLayout()
        self.preview_title = QLabel()
        self.preview_title.setObjectName('small-label')
        preview_head.addWidget(self.preview_title, 1)
        self.preview_open_btn = QPushButton()
        apply_button(self.preview_open_btn, 'ghost', compact=True)
        self.preview_open_btn.clicked.connect(self._open_selected_result)
        self.preview_copy_btn = QPushButton()
        apply_button(self.preview_copy_btn, 'ghost', compact=True)
        self.preview_copy_btn.clicked.connect(self._copy_preview)
        preview_head.addWidget(self.preview_open_btn)
        preview_head.addWidget(self.preview_copy_btn)
        preview_l.addLayout(preview_head)
        self.stack_pin_banner = QFrame()
        self.stack_pin_banner.setObjectName('ops-stack-pin-banner')
        self.stack_pin_banner.setStyleSheet(
            'QFrame#ops-stack-pin-banner {'
            ' background: #F5F1FF; border: 1px solid #D7CCF6; border-radius: 8px;'
            '}'
            'QLabel#ops-stack-pin-text { color: #3A2A78; font-size: 12px; font-weight: 600; background: transparent; }'
        )
        pin_row = QHBoxLayout(self.stack_pin_banner)
        pin_row.setContentsMargins(10, 6, 10, 6)
        pin_row.setSpacing(8)
        self.stack_pin_label = QLabel()
        self.stack_pin_label.setObjectName('ops-stack-pin-text')
        self.stack_pin_label.setWordWrap(True)
        self.stack_pin_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        pin_row.addWidget(self.stack_pin_label, 1)
        self.stack_pin_copy_btn = QPushButton('复制首帧' if self.language == 'zh' else 'Copy frame')
        apply_button(self.stack_pin_copy_btn, 'secondary', compact=True)
        self.stack_pin_copy_btn.setFixedHeight(24)
        self.stack_pin_copy_btn.clicked.connect(self._copy_pinned_stack_frame)
        pin_row.addWidget(self.stack_pin_copy_btn)
        self._pinned_stack_summary = ''
        self.stack_pin_banner.hide()
        preview_l.addWidget(self.stack_pin_banner)
        self.result_preview = QPlainTextEdit()
        self.result_preview.setObjectName('ops-capture-preview')
        self.result_preview.setReadOnly(True)
        self.result_preview.setPlaceholderText('截取完成后，选中左侧一行在这里查看内容（关键字高亮）')
        self.result_preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        from PyQt6.QtGui import QFontDatabase
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        mono.setPointSize(max(9, self.font().pointSize()))
        self.result_preview.setFont(mono)
        preview_l.addWidget(self.result_preview, 1)

        self.result_split = QSplitter(Qt.Orientation.Horizontal)
        self.result_split.setObjectName('ops-capture-result-split')
        self.result_split.setChildrenCollapsible(False)
        self.result_split.setHandleWidth(12)
        self.result_split.addWidget(self.result_table)
        self.result_split.addWidget(preview_host)
        self.result_split.setStretchFactor(0, 2)
        self.result_split.setStretchFactor(1, 3)
        er_l.addWidget(self.result_split, 1)
        capture_l.addWidget(result_card, 1)
        right_l.addWidget(self.capture_workspace, 1)

        self.console = self.terminal
        self.cmd_edit = QLineEdit()
        self.cmd_edit.hide()
        self.cmd_run_btn = QPushButton()
        self.cmd_run_btn.hide()
        self.cmd_prompt = QLabel()
        self.cmd_prompt.hide()
        # compat for old set_language tabs.* calls
        self.tabs = QTabWidget()
        self.tabs.hide()

        self.main_split.addWidget(right_host)
        self.main_split.setStretchFactor(0, 0)
        self.main_split.setStretchFactor(1, 1)
        install_splitter_prefs(
            self.main_split,
            defaults=[368, 776],
            defaults_for_extent=lambda extent: [
                max(356, min(420, int(extent * 0.32))),
                max(480, extent - max(356, min(420, int(extent * 0.32)))),
            ],
            page_id='ops-log',
            tab_id='main-v2',
            min_sizes=[356, 480],
            accessible_name='日志排查主分隔',
        )
        # 允许把左侧拖宽看全路径/表单
        try:
            self.main_split.setCollapsible(0, False)
            self.main_split.setCollapsible(1, False)
            self.main_split.handle(1).setEnabled(True)
        except Exception:
            pass

        self._work_mode = 'session'
        # 页头的「执行到当前终端」与命令栏重复，统一只保留命令栏旁的按钮
        self.cmd_send_btn.hide()
        self._set_work_mode(load_log_settings().get('work_mode') or 'export', persist=False)
        self._refresh_export_selection()

    def _open_log_analysis(self, index):
        self._log_manual_toolbar.setVisible(index == 0)
        self.disconnect_btn.setVisible(index == 0)
        self.header_status.setVisible(index == 0)
        if index != 1 or getattr(self, 'log_analysis_workspace', None) is not None:
            return
        from ui.log_analysis.workspace import LogAnalysisWorkspace
        layout = QVBoxLayout(self._log_ai_placeholder)
        layout.setContentsMargins(0, 0, 0, 0)
        self.log_analysis_workspace = LogAnalysisWorkspace(load_servers, self._log_ai_placeholder)
        self.log_analysis_workspace.set_language(self.language)
        layout.addWidget(self.log_analysis_workspace)

    def _set_work_mode(self, mode: str, persist: bool = True):
        """session（单机终端）| export（多机截取）：左右两侧整体切换工作区。"""
        mode = 'export' if mode == 'export' else 'session'
        self._work_mode = mode
        is_session = mode == 'session'
        if hasattr(self, 'session_ops'):
            self.session_ops.setVisible(is_session)
        if hasattr(self, 'remote_ops'):
            self.remote_ops.setVisible(is_session)
        if hasattr(self, 'server_card'):
            self.server_card.setVisible(is_session)
        if hasattr(self, 'export_ops'):
            self.export_ops.setVisible(not is_session)
        if hasattr(self, 'session_workspace'):
            self.session_workspace.setVisible(is_session)
        if hasattr(self, 'capture_workspace'):
            self.capture_workspace.setVisible(not is_session)
        if hasattr(self, 'result_panel'):
            self.result_panel.setVisible(not is_session)
        if persist:
            try:
                save_log_settings({'work_mode': mode})
            except Exception:
                pass
        if hasattr(self, 'mode_session_btn'):
            self.mode_session_btn.setChecked(is_session)
            self.mode_export_btn.setChecked(not is_session)
        # 会话专属控件（连接/断开/会话状态/执行说明）只在会话模式出现
        for name in ('connect_btn', 'disconnect_btn', 'header_status', 'toolbar_hint'):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setVisible(is_session)
        # 多机截取需要看清服务器地址与日志路径：左栏至少 380px
        left = getattr(self, '_left_scroll', None)
        split = getattr(self, 'main_split', None)
        if left is not None and split is not None and split.orientation() == Qt.Orientation.Horizontal:
            left.setMinimumWidth(self._left_min_width())
            sizes = split.sizes()
            if len(sizes) == 2 and 0 < sizes[0] < left.minimumWidth():
                total = sum(sizes)
                split.setSizes([left.minimumWidth(), max(0, total - left.minimumWidth())])

    def _left_min_width(self) -> int:
        """多机截取要看清地址与日志路径；会话模式也需保证按钮行与目录框不裁切。"""
        return 400 if getattr(self, '_work_mode', 'session') == 'export' else 356


    def _capture_settings(self) -> dict:
        """当前截取配置（优先内存控件，否则读盘）。"""
        s = load_log_settings()
        # 导出区与会话区上下文取可见者
        ctx_widgets = []
        if hasattr(self, 'export_context') and self.export_context is not None and self.export_context.isVisible():
            ctx_widgets.append(self.export_context)
        if hasattr(self, 'context_spin') and self.context_spin is not None and self.context_spin.isVisible():
            ctx_widgets.append(self.context_spin)
        if not ctx_widgets:
            if hasattr(self, 'context_spin') and self.context_spin is not None:
                ctx_widgets.append(self.context_spin)
            elif hasattr(self, 'export_context') and self.export_context is not None:
                ctx_widgets.append(self.export_context)
        if ctx_widgets:
            try:
                s['context_lines'] = int(ctx_widgets[0].value())
            except Exception:
                pass
        if hasattr(self, 'case_check') and self.case_check is not None:
            s['case_insensitive'] = bool(self.case_check.isChecked())
        if hasattr(self, 'tail_spin') and self.tail_spin is not None:
            try:
                s['tail_lines'] = int(self.tail_spin.value())
            except Exception:
                pass
        if hasattr(self, 'workers_spin') and self.workers_spin is not None:
            try:
                s['max_workers'] = int(self.workers_spin.value())
            except Exception:
                pass
        if hasattr(self, 'timeout_spin') and self.timeout_spin is not None:
            try:
                s['timeout_sec'] = int(self.timeout_spin.value())
            except Exception:
                pass
        return s

    def _open_log_settings(self):
        dialog = LogSettingsDialog(self.language, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        vals = dialog.values()
        # keep export_dir from UI
        if hasattr(self, 'export_dir_edit'):
            vals['export_dir'] = self.export_dir_edit.text().strip()
        save_log_settings(vals)
        self._load_settings_to_ui()
        if hasattr(self, 'remote_toggle_btn'):
            show = bool(vals.get('show_remote_browser'))
            self.remote_toggle_btn.setChecked(show)
            self._toggle_remote_browser(show)

    def _toggle_remote_browser(self, checked: bool):
        if hasattr(self, 'remote_body'):
            self.remote_body.setVisible(bool(checked))
        zh = self.language == 'zh'
        if hasattr(self, 'remote_toggle_btn'):
            self.remote_toggle_btn.setText(('收起' if checked else '展开') if zh else ('Hide' if checked else 'Show'))

    def _toggle_server_list(self, checked: bool = False):
        """兼容旧调用：改为打开管理弹框。"""
        self._open_server_manage_dialog()

    def _open_server_manage_dialog(self):
        dlg = ServerManageDialog(
            self.language,
            servers=self._servers,
            categories=self._categories,
            parent=self,
        )
        try:
            dlg.exec()
            servers, categories, changed = dlg.result_data()
        finally:
            dlg.deleteLater()
        prefer = self.server_combo.currentData() if hasattr(self, 'server_combo') else None
        self._servers = servers
        self._categories = categories
        if changed:
            # 已在对话框内 persist；这里刷新 UI
            pass
        self._reload_servers()
        if prefer and hasattr(self, 'server_combo'):
            idx = self.server_combo.findData(prefer)
            if idx >= 0:
                self.server_combo.setCurrentIndex(idx)
        self._on_server_selected()

    def _on_server_combo_changed(self, *_args):
        if not hasattr(self, 'server_combo'):
            return
        self._on_server_selected()

    def _sync_server_combo(self, prefer_id: str | None = None):
        """刷新顶部服务器下拉。"""
        if not hasattr(self, 'server_combo'):
            return
        prefer = prefer_id
        if not prefer:
            prefer = self.server_combo.currentData()
        self.server_combo.blockSignals(True)
        self.server_combo.clear()
        for server in self._servers:
            label = self._server_label(server, with_category=True)
            self.server_combo.addItem(label, server.get('id'))
            # IP/端口信息放到 tooltip，保持下拉列表简洁
            idx = self.server_combo.count() - 1
            host = server.get('host') or ''
            port = server.get('port') or 22
            self.server_combo.setItemData(idx, f"{host}:{port}", Qt.ItemDataRole.ToolTipRole)
        if prefer:
            idx = self.server_combo.findData(prefer)
            if idx >= 0:
                self.server_combo.setCurrentIndex(idx)
        self.server_combo.blockSignals(False)
        size_combo(self.server_combo, fill=True)

    def _start_guided_tour(self):
        zh = self.language == 'zh'
        steps = [
            (
                self.server_toggle_btn,
                '配置 SSH 服务器' if zh else 'Configure SSH servers',
                '点击「管理」添加服务器 IP、账号密码/密钥以及各服务的日志路径，支持分组管理。'
                if zh else
                'Click Manage to add SSH hosts, credentials, and service log paths.',
            ),
            (
                self.connect_btn,
                '连接独立终端会话' if zh else 'Connect terminal session',
                '选好服务器后点击紫色「连接本会话」，打开交互式终端；支持多标签同时连多台主机。'
                if zh else
                'Select a host and click Connect; each terminal tab keeps an independent SSH session.',
            ),
            (
                self.mode_seg,
                '单机排查 / 多机截取切换' if zh else 'Session vs. Multi-host capture',
                '「会话」用于单机终端、预览日志与浏览远端目录；切到「多机截取」可并行检索并批量导出多台服务器日志。'
                if zh else
                'Use Session for single-host terminal/files, or Multi-host capture for parallel log export.',
            ),
            (
                self.log_workspaces.tabBar(),
                'AI 日志与系统排查' if zh else 'AI Log & System Investigation',
                '切到顶部「AI 日志与系统排查」标签，可聚合扫描本地/远端日志并用内网大模型定位根因。'
                if zh else
                'Switch to the AI tab to scan logs, monitor Linux hosts, and analyze anomalies with your intranet LLM.',
            ),
        ]
        start_guided_tour(self, steps, module_title='日志排查' if zh else 'Log Investigation', language=self.language)

    # ── 语言 ────────────────────────────────────────────
    def set_language(self, language):
        self.language = language
        analysis = getattr(self, 'log_analysis_workspace', None)
        if analysis is not None:
            analysis.set_language(language)
        zh = language == 'zh'
        self.title_label.setText('日志排查' if zh else 'Log Investigation')
        self.subtitle_label.setText('SSH 会话 · 远端目录 · 日志检索与批量导出' if zh else 'SSH sessions · remote files · log search and batch export')
        self.title_label.show()
        if hasattr(self, 'mode_session_btn'):
            self.mode_session_btn.setText('会话' if zh else 'Session')
            self.mode_export_btn.setText('多机截取' if zh else 'Multi-host capture')
        if hasattr(self, 'settings_btn'):
            self.settings_btn.setText('设置' if zh else 'Settings')
            self.settings_btn.setToolTip(
                '上下文行数 / 并行 / 超时 / 忽略大小写等' if zh else 'Context, parallel, timeout, case…'
            )
        if hasattr(self, 'toolbar_export_btn'):
            self.toolbar_export_btn.setText('多机截取' if zh else 'Multi-host capture')
            self.toolbar_export_btn.setToolTip(
                '勾选多台服务器同时截取日志' if zh else 'Capture logs from several hosts at once'
            )
        if hasattr(self, 'toolbar_hint'):
            self.toolbar_hint.setText(
                '仅在当前 SSH 会话执行；命令会记入本机历史。'
                if zh else
                'Runs only on the current SSH session; commands are saved to local history.'
            )
        if hasattr(self, 'more_btn'):
            self._rebuild_more_menu()
        if hasattr(self, 'remote_toggle_btn'):
            checked = self.remote_toggle_btn.isChecked()
            self.remote_toggle_btn.setText(('收起' if checked else '展开') if zh else ('Hide' if checked else 'Show'))
        if hasattr(self, 'server_toggle_btn'):
            self.server_toggle_btn.setText('管理服务器' if zh else 'Manage')
            self.server_toggle_btn.setToolTip(
                '在弹框中新增/编辑/删除服务器' if zh else 'Manage hosts in a dialog'
            )
        if hasattr(self, 'tabs') and self.tabs.isVisible():
            try:
                self.tabs.setTabText(0, '会话浏览' if zh else 'Session')
                self.tabs.setTabText(1, '批量导出' if zh else 'Batch export')
            except Exception:
                pass
        self.server_title.setText('服务器与日志' if zh else 'Servers & logs')
        self.remote_title.setText('远端目录' if zh else 'Remote files')
        self.quick_title.setText('日志截取' if zh else 'Log extract')
        self.console_title.setText('终端' if zh else 'Terminal')
        self.export_server_title.setText('截取目标（勾选服务器 / 服务）' if zh else 'Capture targets')
        self.export_rule_title.setText('截取与导出' if zh else 'Extract & export')
        self.result_title.setText('截取结果' if zh else 'Capture results')
        self.preview_open_btn.setText('打开文件' if zh else 'Open file')
        self.preview_copy_btn.setText('复制' if zh else 'Copy')
        if not self.result_preview.toPlainText():
            self.preview_title.setText('选中左侧结果查看截取内容' if zh else 'Select a result to preview')
        self.add_btn.setText('新增' if zh else 'Add')
        self.edit_btn.setText('编辑' if zh else 'Edit')
        self.del_btn.setText('删除' if zh else 'Delete')
        if hasattr(self, 'test_btn'):
            self.test_btn.setText('测试连接' if zh else 'Test SSH')
            self.test_btn.setToolTip(
                '检测选中服务器的 SSH 连通性（不打开完整会话）'
                if zh else
                'Test SSH connectivity of the selected server'
            )
        if hasattr(self, 'manage_cat_btn'):
            self.manage_cat_btn.setText('分类' if zh else 'Categories')
            self.manage_cat_btn.setToolTip('管理服务器分类（集成/模拟/自定义）' if zh else 'Manage server categories')
        self._fill_category_filter(preserve=True)
        self.path_up_btn.setText('↑ 上级' if zh else '↑ Up')
        self.path_up_btn.setToolTip('返回上一级目录' if zh else 'Parent directory')
        self.path_go_btn.setText('打开' if zh else 'Go')
        self.path_go_btn.setToolTip('打开上方路径中的目录' if zh else 'Open path')
        self.path_refresh_btn.setToolTip('刷新当前目录' if zh else 'Refresh')
        self.download_btn.setText('↓ 下载' if zh else '↓ Save')
        self.download_btn.setToolTip(
            '把选中的文件下载到本机。文件夹请双击进入后再选文件'
            if zh else
            'Download the selected file. Open a folder and pick a file'
        )
        self.use_path_btn.setText('✓ 选用' if zh else '✓ Use')
        self.use_path_btn.setToolTip(
            '目录：绑定为日志目录并刷新文件列表；文件：绑定父目录并选中该日志'
            if zh else
            'Folder: bind as log dir; file: bind parent dir and select file'
        )
        self.remote_hint.setText(
            '双击目录进入；双击 .log 填入「日志文件」；点「选用」绑定目录或文件。'
            if zh else
            'Double-click folder/file; Use to bind log dir or file.'
        )
        self.preview_btn.setText('预览' if zh else 'Preview')
        self.run_grep_btn.setText('▷ 截取' if zh else '▷ Grep')
        self.tail_btn.setText('看尾部' if zh else 'Tail')
        if hasattr(self, 'session_export_btn'):
            self.session_export_btn.setText('导出' if zh else 'Export')
            self.session_export_btn.setToolTip(
                '按当前服务/日志文件/关键字导出到本地（关键字建文件夹，文件名为 IP-服务.log）'
                if zh else
                'Export current log by keyword into keyword folder as IP-service.log'
            )
        self.clear_console_btn.setText('清空终端显示' if zh else 'Clear terminal')
        self.focus_term_btn.setText('聚焦终端' if zh else 'Focus term')
        if hasattr(self, 'new_term_btn'):
            self.new_term_btn.setText('新终端' if zh else 'New term')
            self.new_term_btn.setToolTip('新增多标签终端（最多4个）' if zh else 'New terminal tab (max 4)')
        self.select_all_btn.setText('全选' if zh else 'All')
        self.select_none_btn.setText('全不选' if zh else 'None')
        self._refresh_export_selection()
        self.open_dir_btn.setText('打开目录' if zh else 'Open folder')
        self.case_check.setText('忽略大小写' if zh else 'Ignore case')
        self.export_case.setText('忽略大小写' if zh else 'Ignore case')
        self.stream_note.setText(
            '连接后可在右侧终端里直接输入 Linux 命令。'
            if zh else
            'After connect, type Linux commands in the right terminal.'
        )
        self.remote_hint.setText(
            '连接后可浏览服务器目录；双击文件可填到「日志路径」。'
            if zh else
            'Browse remote dirs after connect; double-click fills log path.'
        )
        # 底部灰字说明改为终端标题 tooltip，避免常驻占高
        hint = (
            '每个终端标签是独立会话：连接/主机/服务/路径互不影响。'
            '新开标签默认未连接，不会断开其它标签。Backspace 可删；「历史」可带入命令。'
            if zh else
            'Each terminal tab is an independent session. New tab does not disconnect others.'
        )
        self.term_hint.setText(hint)
        self.term_hint.hide()
        if hasattr(self, 'console_title'):
            self.console_title.setToolTip(hint)
        self.path_edit.setPlaceholderText('例如 /app/logs' if zh else '/var/log')
        self.log_path_edit.setPlaceholderText('服务器上的日志完整路径' if zh else 'Remote log path')
        self.keyword_edit.setPlaceholderText(
            '多个关键字用逗号分隔，第一个为主关键字' if zh else 'Comma-separated; first is primary'
        )
        if hasattr(self, 'extra_edit'):
            self.extra_edit.setPlaceholderText('')
        self.export_keyword.setPlaceholderText(
            '多个关键字用逗号分隔，第一个为主关键字' if zh else 'Comma-separated; first is primary'
        )
        if hasattr(self, 'export_extra'):
            self.export_extra.setPlaceholderText('')
        for key, lab in {
            'service': '服务' if zh else 'Service',
            'log_path': '日志目录' if zh else 'Log dir',
            'log_file': '日志文件' if zh else 'Log file',
            'keyword': '关键字' if zh else 'Keywords',
            'context': '上下文行' if zh else 'Context lines',
            'extra': '关键字' if zh else 'Keywords',
        }.items():
            if key in self._form_labels:
                self._form_labels[key].setText(lab)
        if hasattr(self, 'refresh_logs_btn'):
            self.refresh_logs_btn.setToolTip(
                '刷新目录下的日志文件列表（最新在前）' if zh else 'Refresh log files'
            )
        if hasattr(self, 'log_file_combo'):
            self.log_file_combo.setToolTip(
                '绑定目录后选择具体 .log（如按天生成的文件）' if zh else 'Select .log under directory'
            )
        if hasattr(self, 'log_path_edit'):
            self.log_path_edit.setPlaceholderText(
                '可填日志目录（推荐）或单个文件路径' if zh else 'Log directory or file'
            )
        for key, lab in {
            'keyword': '关键字' if zh else 'Keywords',
            'context': '上下文行' if zh else 'Context lines',
            'export_dir': '保存到' if zh else 'Save to',
            'extra': '关键字' if zh else 'Keywords',
        }.items():
            if key in self._export_labels:
                self._export_labels[key].setText(lab)
        if hasattr(self, 'export_server_list') and self.export_server_list.columnCount() >= 3:
            self.export_server_list.setHeaderLabels(
                ['服务器 / 服务', '地址 / 日志路径', '指定文件'] if zh else
                ['Host / service', 'Address / log path', 'File']
            )
        if hasattr(self, 'session_export_btn'):
            self.session_export_btn.setToolTip(
                '弹框选择导出文件夹，再按当前服务/日志/关键字导出'
                if zh else
                'Pick folder then export current session log'
            )
        if hasattr(self, 'export_path_hint'):
            self.export_path_hint.setText(
                '勾选上方多台服务器/服务即可批量并行导出；'
                '使用各机服务配置路径（目录自动取最新 .log）。'
                if zh else
                'Check hosts/services for parallel export; paths from each service config.'
            )
        self.remote_tree.setHeaderLabels(
            ['名称', '类型', '大小', '修改时间'] if zh else ['Name', 'Type', 'Size', 'Modified']
        )
        self.path_edit.setPlaceholderText('当前目录路径，回车打开' if zh else 'Current directory path')
        self.remote_hint.setText(
            '双击文件夹进入。选中文件后点「下载」保存到本机；「选用」只绑定日志路径，不会下载。'
            if zh else
            'Double-click a folder to enter it. Download saves the selected file. Use only binds a log path.'
        )
        self.result_table.setHorizontalHeaderLabels(
            ['服务器', '服务', '状态', '行数', '本地文件', '时间'] if zh else ['Server', 'Service', 'Status', 'Lines', 'File', 'Time']
        )
        if self.dep_note is not None:
            self.dep_note.setText('未检测到 paramiko' if zh else 'paramiko missing')
        self.status_label.setText('就绪' if zh else 'Ready')

        if hasattr(self, 'cmd_send_btn'):
            self.cmd_send_btn.setText('执行到当前终端' if zh else 'Run on current terminal')
            self.cmd_send_btn.setToolTip(
                '对当前终端执行并记入本机历史' if zh else 'Run on current terminal + local history'
            )
        if hasattr(self, 'cmd_send_bottom_btn'):
            self.cmd_send_bottom_btn.setText('执行到当前终端' if zh else 'Run on current terminal')
            self.cmd_send_bottom_btn.setToolTip(
                '对当前终端执行并记入本机历史（次要入口）'
                if zh else
                'Run on current terminal + local history (secondary)'
            )
        if hasattr(self, 'cmd_fill_terminal_btn'):
            self.cmd_fill_terminal_btn.setText('填入终端' if zh else 'Fill terminal')
            self.cmd_fill_terminal_btn.setToolTip(
                '把最近预览/截取/看尾部生成的命令填入输入框（不执行）'
                if zh else
                'Fill input with last preview/grep/tail command (does not run)'
            )
        if hasattr(self, 'cmd_fill_btn'):
            self.cmd_fill_btn.setText('历史' if zh else 'History')
            self.cmd_fill_btn.setToolTip(
                '打开带日期的命令历史，可带入或对当前终端执行'
                if zh else
                'History with dates; fill or run on current terminal'
            )
        # 刷新标签文案与关闭 tooltip
        if hasattr(self, 'term_tabs'):
            for i in range(self.term_tabs.count()):
                connected = False
                if 0 <= i < len(getattr(self, '_term_sessions', [])):
                    s = self._term_sessions[i]
                    connected = bool(s.get('client') and s.get('connected'))
                self._apply_tab_chrome(i, connected=connected)
        if hasattr(self, 'nl_query_btn'):
            self.nl_query_btn.setText('AI 生成' if zh else 'NL query')
            self.nl_query_btn.setToolTip(
                '把中文排查意图转成只读 Linux 命令（禁止删除/重启）' if zh else 'Natural language to read-only Linux commands'
            )
            self.exec_query_btn.setText('执行查询' if zh else 'Run query')
            self.exec_query_btn.setToolTip(
                '仅白名单只读命令可执行' if zh else 'Only allowlisted read-only commands'
            )
            self._refresh_linux_query_buttons()
        if hasattr(self, 'cmd_input'):
            self.cmd_input.setPlaceholderText(
                '输入 Linux 命令回车执行，或输入中文点「AI 生成」…' if zh else 'Enter Linux command to run, or Chinese intent for AI query…'
            )
        self._update_connect_button_text()

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import page_spacing_for_mode, set_subtitle_visible
        from ui.splitter_prefs import install_splitter_prefs, layout_bucket
        if hasattr(self, '_page_root_layout') and self._page_root_layout is not None:
            self._page_root_layout.setSpacing(page_spacing_for_mode(mode, low_height))
        set_subtitle_visible(self.subtitle_label, low_height or mode == 'narrow')
        if not hasattr(self, 'main_split'):
            return
        if mode == 'narrow':
            self.main_split.setOrientation(Qt.Orientation.Vertical)
            for i in range(self.main_split.count()):
                w = self.main_split.widget(i)
                if w is not None:
                    w.setMinimumHeight(220 if i == 1 else 200)
                    w.setMinimumWidth(0)
        elif mode == 'compact':
            self.main_split.setOrientation(Qt.Orientation.Horizontal)
            for i in range(self.main_split.count()):
                w = self.main_split.widget(i)
                if w is not None:
                    w.setMinimumWidth(self._left_min_width() if i == 0 else 400)
                    w.setMinimumHeight(0)
        else:
            self.main_split.setOrientation(Qt.Orientation.Horizontal)
            for i in range(self.main_split.count()):
                w = self.main_split.widget(i)
                if w is not None:
                    w.setMinimumWidth(self._left_min_width() if i == 0 else 480)
                    w.setMinimumHeight(0)
        install_splitter_prefs(
            self.main_split,
            defaults=[368, 776] if mode != 'narrow' else [240, 420],
            defaults_for_extent=(lambda extent: [
                max(356, min(420, int(extent * 0.32))),
                max(400, extent - max(356, min(420, int(extent * 0.32)))),
            ])
                if mode != 'narrow' else None,
            page_id='ops-log',
            tab_id='main-v2',
            bucket=layout_bucket(mode),
            min_sizes=(
                [200, 220] if mode == 'narrow'
                else [320, 400] if mode == 'compact'
                else [356, 480]
            ),
            accessible_name='日志排查主分隔',
        )

    # ── 服务器列表 / 分类 ──────────────────────────────────────
    def _fill_category_filter(self, preserve: bool = True):
        if not hasattr(self, 'category_filter'):
            return
        zh = self.language == 'zh'
        current = self._category_filter if preserve else 'all'
        self.category_filter.blockSignals(True)
        self.category_filter.clear()
        self.category_filter.addItem('全部分类' if zh else 'All categories', 'all')
        for cat in sorted(self._categories, key=lambda c: (int(c.get('sort') or 0), c.get('name') or '')):
            self.category_filter.addItem(cat.get('name') or DEFAULT_CATEGORY_NAME, cat.get('id'))
        idx = self.category_filter.findData(current)
        self.category_filter.setCurrentIndex(idx if idx >= 0 else 0)
        self._category_filter = self.category_filter.currentData() or 'all'
        self.category_filter.blockSignals(False)

    def _on_category_filter_changed(self, *_args):
        if not hasattr(self, 'category_filter'):
            return
        self._category_filter = self.category_filter.currentData() or 'all'
        self._reload_servers(keep_filter=True)

    def _manage_categories(self):
        dialog = CategoryManageDialog(
            self.language, categories=self._categories, servers=self._servers, parent=self,
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            cats, servers = dialog.result_data()
        finally:
            dialog.deleteLater()
        save_server_store(servers=servers, categories=cats)
        self._reload_servers()

    def _server_label(self, server: dict, *, with_category: bool = True) -> str:
        names = category_name_map(self._categories)
        cid = server.get('category_id') or UNCATEGORIZED_ID
        cname = names.get(cid) or server.get('group') or ''
        # 下拉框只展示分类和名称，不展示 IP（IP 在 tooltip 中可查）
        base = f"{server.get('name')}"
        if with_category and cname and cid != UNCATEGORIZED_ID:
            return f'[{cname}] {base}'
        return base

    def _ordered_servers_for_list(self) -> list[tuple[dict | None, dict | None]]:
        """返回 [(header_cat|None, server|None), ...] 用于分组展示。"""
        filt = getattr(self, '_category_filter', 'all') or 'all'
        servers = list(self._servers)
        if filt != 'all':
            servers = [s for s in servers if (s.get('category_id') or UNCATEGORIZED_ID) == filt]
        cat_order = {
            c.get('id'): i
            for i, c in enumerate(
                sorted(self._categories, key=lambda c: (int(c.get('sort') or 0), c.get('name') or ''))
            )
        }
        servers.sort(
            key=lambda s: (
                cat_order.get(s.get('category_id') or UNCATEGORIZED_ID, 999),
                (s.get('name') or '').casefold(),
                s.get('host') or '',
            )
        )
        rows: list[tuple[dict | None, dict | None]] = []
        if filt != 'all':
            for s in servers:
                rows.append((None, s))
            return rows
        last_cid = object()
        names = category_name_map(self._categories)
        for s in servers:
            cid = s.get('category_id') or UNCATEGORIZED_ID
            if cid != last_cid:
                rows.append((
                    {'id': cid, 'name': names.get(cid) or DEFAULT_CATEGORY_NAME},
                    None,
                ))
                last_cid = cid
            rows.append((None, s))
        return rows

    def _reload_servers(self, keep_filter: bool = False):
        store = load_server_store()
        self._servers = list(store.get('servers') or [])
        self._categories = list(store.get('categories') or [])
        if not keep_filter:
            self._fill_category_filter(preserve=True)
        current_id = None
        if hasattr(self, 'server_combo') and self.server_combo.currentData():
            current_id = self.server_combo.currentData()
        elif self.server_list.currentItem():
            data = self.server_list.currentItem().data(Qt.ItemDataRole.UserRole)
            if isinstance(data, str) and not str(data).startswith('__cat__:'):
                current_id = data
        self.server_list.clear()
        self.export_server_list.clear()
        zh = self.language == 'zh'
        for header, server in self._ordered_servers_for_list():
            if header is not None:
                title = header.get('name') or DEFAULT_CATEGORY_NAME
                item = QListWidgetItem(f'—— {title} ——')
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setData(Qt.ItemDataRole.UserRole, f"__cat__:{header.get('id')}")
                try:
                    from ui.theme_manager import ThemeManager
                    from PyQt6.QtGui import QColor, QBrush
                    pal = ThemeManager.instance().palette()
                    item.setForeground(QBrush(QColor(pal.get('TEXT_MUTED', '#7B847E'))))
                except Exception:
                    pass
                font = item.font()
                font.setBold(True)
                item.setFont(font)
                self.server_list.addItem(item)
                continue
            if server is None:
                continue
            label = self._server_label(server, with_category=False)
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, server.get('id'))
            tip_parts = [
                f"{'分类' if zh else 'Category'}：{category_name_map(self._categories).get(server.get('category_id') or UNCATEGORIZED_ID, DEFAULT_CATEGORY_NAME)}"
            ]
            if server.get('default_log_path'):
                tip_parts.append(str(server.get('default_log_path')))
            item.setToolTip('\n'.join(tip_parts))
            self.server_list.addItem(item)

        # 导出树：服务器 → 服务路径（可多选）
        self._fill_export_tree()
        if current_id:
            for i in range(self.server_list.count()):
                if self.server_list.item(i).data(Qt.ItemDataRole.UserRole) == current_id:
                    self.server_list.setCurrentRow(i)
                    break
        self._sync_server_combo(prefer_id=current_id)
        # 列表选中变化后同步抓取区
        if self.server_list.currentItem():
            self._on_server_selected()
        elif self.server_combo.count():
            self._on_server_combo_changed()

    def _on_server_activated(self, item):
        if not item:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(data, str) and str(data).startswith('__cat__:'):
            return
        self._connect_session()

    def _load_settings_to_ui(self):
        s = load_log_settings()
        if hasattr(self, 'context_spin'):
            self.context_spin.setValue(int(s.get('context_lines') or 20))
        if hasattr(self, 'export_context'):
            self.export_context.setValue(int(s.get('context_lines') or 20))
        if hasattr(self, 'workers_spin'):
            self.workers_spin.setValue(int(s.get('max_workers') or 4))
        if hasattr(self, 'timeout_spin'):
            self.timeout_spin.setValue(int(s.get('timeout_sec') or 60))
        if hasattr(self, 'case_check'):
            self.case_check.setChecked(bool(s.get('case_insensitive', True)))
        if hasattr(self, 'export_case'):
            self.export_case.setChecked(bool(s.get('case_insensitive', True)))
        if hasattr(self, 'tail_spin'):
            self.tail_spin.setValue(int(s.get('tail_lines') or 100))
        if hasattr(self, 'export_dir_edit'):
            self.export_dir_edit.setText(str(s.get('export_dir') or ''))
        self._reload_log_presets_combo(s.get('presets'))
        # 会话模式默认展示远端目录；设置项仅控制「是否默认展开」
        if hasattr(self, 'remote_toggle_btn'):
            show = bool(s.get('show_remote_browser', True))
            self.remote_toggle_btn.blockSignals(True)
            self.remote_toggle_btn.setChecked(show)
            self.remote_toggle_btn.blockSignals(False)
            self._toggle_remote_browser(show)
        # 管理服务器已改为弹框，不再在此切换展开状态

    def _persist_settings_from_ui(self):
        s = self._capture_settings()
        if hasattr(self, 'export_dir_edit'):
            s['export_dir'] = self.export_dir_edit.text().strip()
        if hasattr(self, 'remote_toggle_btn'):
            s['show_remote_browser'] = bool(self.remote_toggle_btn.isChecked())
        save_log_settings(s)

    def _current_server(self) -> dict | None:
        sid = None
        # 优先读用户实际操作的下拉框 server_combo
        if hasattr(self, 'server_combo'):
            sid = self.server_combo.currentData()
        if not sid:
            item = self.server_list.currentItem() if hasattr(self, 'server_list') else None
            if item:
                data = item.data(Qt.ItemDataRole.UserRole)
                if isinstance(data, str) and not str(data).startswith('__cat__:'):
                    sid = data
        if not sid:
            return None
        for s in self._servers:
            if s.get('id') == sid:
                return s
        return None

    def _on_server_selected(self):
        if self._restoring_session:
            return
        server = self._current_server()
        self._refresh_service_combo(server)
        if server and not self.log_path_edit.text().strip():
            path = primary_log_path(server)
            if path:
                self.log_path_edit.setText(path)
        sess = self._current_session()
        if sess is not None and server:
            sess['server_id'] = server.get('id')
        self._refresh_output_context()

    def _refresh_output_context(self):
        if not hasattr(self, 'output_context_label'):
            return
        server = self._current_server()
        if not server:
            self.output_context_label.setText('')
            return
        name = str(server.get('name') or server.get('host') or '')
        svc = self.service_combo.currentText().strip() if hasattr(self, 'service_combo') else ''
        path = self._effective_log_path() if hasattr(self, '_effective_log_path') else (
            self.log_path_edit.text().strip() if hasattr(self, 'log_path_edit') else ''
        )
        parts = [name]
        if svc:
            parts.append(svc)
        # 右侧状态只展示主机+服务名，路径太长难看，放到 tooltip
        self.output_context_label.setText(' · '.join(parts))
        self.output_context_label.setToolTip(path or '')

    @staticmethod
    def _server_for_store(data: dict) -> dict:
        """落盘前处理：未勾选保存密码则不写 password_token。"""
        item = dict(data or {})
        skip = bool(item.pop('_skip_persist_password', False))
        if skip:
            item.pop('password', None)
            item['password_token'] = ''
        return item

    def _add_server(self):
        dialog = ServerEditorDialog(self.language, categories=self._categories, parent=self, mode='add')
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            cats = dialog.categories()
            data = dialog.server_data()
        finally:
            dialog.deleteLater()
        self._categories = cats
        self._servers.append(self._server_for_store(data))
        save_server_store(servers=self._servers, categories=self._categories)
        self._reload_servers()
        zh = self.language == 'zh'
        # 轻提示：是否已保存密码
        last = self._servers[-1] if self._servers else {}
        if last.get('password_token') or last.get('password'):
            show_success(self, 'PengTools', '服务器已添加，密码已加密保存' if zh else 'Server added; password saved encrypted')
        else:
            show_success(self, 'PengTools', '服务器已添加' if zh else 'Server added')

    def _edit_server(self):
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if self.language == 'zh' else 'Select a server')
            return
        dialog = ServerEditorDialog(
            self.language, server=server, categories=self._categories, parent=self, mode='edit',
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            cats = dialog.categories()
            data = dialog.server_data()
        finally:
            dialog.deleteLater()
        self._categories = cats
        updated = self._server_for_store(data)
        self._servers = [updated if s.get('id') == server.get('id') else s for s in self._servers]
        save_server_store(servers=self._servers, categories=self._categories)
        self._reload_servers()

    def _clone_server(self):
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if zh else 'Select a server')
            return
        draft = clone_server_config(
            server,
            existing_names=[s.get('name') or '' for s in self._servers],
            name_suffix='副本' if zh else 'Copy',
            generate_id=False,
        )
        dialog = ServerEditorDialog(
            self.language, server=draft, categories=self._categories, parent=self, mode='clone',
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            cats = dialog.categories()
            data = dialog.server_data()
        finally:
            dialog.deleteLater()
        data['id'] = data.get('id') or uuid.uuid4().hex[:12]
        self._categories = cats
        self._servers.append(self._server_for_store(data))
        save_server_store(servers=self._servers, categories=self._categories)
        self._reload_servers()

    def _copy_server_ssh_cmd(self):
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            return
        cmd = format_ssh_command(server)
        if not cmd:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(cmd)
        if hasattr(self, 'session_status'):
            self.session_status.setText(
                f'已复制 SSH 命令：{cmd}' if zh else f'Copied SSH command: {cmd}'
            )

    def _delete_server(self):
        server = self._current_server()
        if not server:
            return
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '删除服务器' if zh else 'Delete server',
            f'确定删除服务器「{server.get("name")}」吗？' if zh else f'Delete {server.get("name")}?',
            confirm_text='删除' if zh else 'Delete',
            danger=True,
        ):
            return
        sid = server.get('id')
        # 所有使用该服务器的会话标签都断开（不影响其它主机会话）
        for sess in list(getattr(self, '_term_sessions', []) or []):
            if sess.get('server_id') == sid:
                try:
                    self._close_session_resources(sess)
                    sess['server_id'] = None
                except Exception:
                    pass
        self._servers = [s for s in self._servers if s.get('id') != sid]
        save_server_store(servers=self._servers, categories=self._categories)
        self._reload_servers()
        if hasattr(self, 'term_tabs'):
            self._restore_session_at(self.term_tabs.currentIndex())

    def _show_server_menu(self, point):
        item = self.server_list.itemAt(point)
        if not item:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(data, str) and str(data).startswith('__cat__:'):
            return
        self.server_list.setCurrentItem(item)
        zh = self.language == 'zh'
        menu = QMenu(self)
        menu.addAction('测试连接' if zh else 'Test SSH', self._test_selected_server)
        menu.addAction('连接会话' if zh else 'Connect session', self._connect_session)
        menu.addSeparator()
        menu.addAction('编辑' if zh else 'Edit', self._edit_server)
        menu.addAction('复制连接并新增…' if zh else 'Clone connection…', self._clone_server)
        menu.addAction('复制 SSH 命令' if zh else 'Copy SSH command', self._copy_server_ssh_cmd)
        menu.addSeparator()
        menu.addAction('删除' if zh else 'Delete', self._delete_server)
        menu.exec(self.server_list.viewport().mapToGlobal(point))

    def _cancel_list_ssh_test(self):
        self._ssh_test_gen += 1
        worker = getattr(self, '_ssh_test_worker', None)
        fin_cb = getattr(self, '_ssh_test_finished_cb', None)
        self._ssh_test_worker = None
        self._ssh_test_finished_cb = None
        if worker is not None:
            _retire_ssh_test_worker(worker, cancel=True, disconnect_finished=fin_cb)

    def _test_selected_server(self):
        """列表上直接测 SSH，不打开编辑框、不进入交互终端。"""
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择一台服务器' if zh else 'Select a server first')
            return
        if not paramiko_available():
            show_warning(self, 'PengTools', '未安装 paramiko，无法测试 SSH' if zh else 'paramiko missing')
            return
        if not server_has_credentials(server):
            show_warning(
                self, 'PengTools',
                '该服务器未保存密码，请先「编辑」并保存密码后再测'
                if zh else
                'No saved password; edit the server first',
            )
            return
        if getattr(self, '_ssh_test_worker', None) is not None and self._ssh_test_worker.isRunning():
            show_warning(self, 'PengTools', '已有测试在进行中' if zh else 'A test is already running')
            return
        name = server.get('name') or server.get('host')
        self.session_status.setText(f'正在测试 SSH：{name} …' if zh else f'Testing SSH: {name} …')
        # The list test already uses the status line. Do not also retitle the
        # hidden test button or add a second ring beside that label.
        timeout = 15
        if hasattr(self, 'timeout_spin'):
            try:
                timeout = max(5, min(60, int(self.timeout_spin.value())))
            except Exception:
                timeout = 15
        self._ssh_test_gen += 1
        gen = self._ssh_test_gen

        def _on_ok(result: dict):
            if gen != self._ssh_test_gen or self._closing:
                return
            self._on_list_ssh_test_ok(result)

        def _on_err(message: str):
            if gen != self._ssh_test_gen or self._closing:
                return
            self._on_list_ssh_test_err(message)

        def _on_done():
            if gen != self._ssh_test_gen:
                return
            self._ssh_test_worker = None
            self._ssh_test_finished_cb = None
            self._on_list_ssh_test_done()

        self._ssh_test_finished_cb = _on_done
        if getattr(self, '_list_ssh_loading', None) is None:
            from ui.aurora_progress import AuroraProgress
            self._list_ssh_loading = AuroraProgress(self)
        self._list_ssh_loading.start_busy(f'正在测试 SSH：{name}…' if zh else f'Testing SSH: {name}…')
        self._ssh_test_worker = _start_managed_ssh_test(
            server,
            password_override=None,
            timeout_sec=timeout,
            on_ok=_on_ok,
            on_err=_on_err,
            on_finished=_on_done,
        )

    def _on_list_ssh_test_done(self):
        return

    def _on_list_ssh_test_ok(self, result: dict):
        if self._closing:
            return
        if getattr(self, '_list_ssh_loading', None) is not None:
            self._list_ssh_loading.finish('SSH 连通正常' if self.language == 'zh' else 'SSH reachable')
        text = format_connection_ok(result, self.language)
        self.session_status.setText(text.replace('\n', '  ·  '))
        if self.isVisible():
            show_success(self, 'PengTools · SSH', text)

    def _on_list_ssh_test_err(self, message: str):
        if self._closing:
            return
        zh = self.language == 'zh'
        if getattr(self, '_list_ssh_loading', None) is not None:
            self._list_ssh_loading.fail('SSH 连接失败' if zh else 'SSH failed')
        msg = message or ('连接失败' if zh else 'Connection failed')
        self.session_status.setText(('测试失败：' if zh else 'Failed: ') + msg)
        if self.isVisible():
            show_error(self, 'PengTools · SSH', msg)

    # ── 控制台 / 终端 ──────────────────────────────────
    def _console_append(self, text: str, *, prefix: str = ''):
        msg = (prefix + text) if prefix else text
        if not msg.endswith('\n'):
            msg += '\n'
        term = self._current_terminal() if hasattr(self, '_current_terminal') else getattr(self, 'terminal', None)
        if term is not None and hasattr(term, 'append_system'):
            term.append_system(msg)
        elif hasattr(self, 'console') and hasattr(self.console, 'appendPlainText'):
            self.console.appendPlainText(msg.rstrip('\n'))

    def _console_banner(self, title: str):
        line = '─' * 48
        self._console_append(f'\n{line}\n{title}\n{line}')

    # ── 会话连接（仅当前标签） ──────────────────────────
    def _set_session_connected(self, connected: bool):
        widgets = [
            self.path_up_btn, self.path_edit, self.path_go_btn, self.path_refresh_btn,
            self.download_btn, self.use_path_btn, self.remote_tree, self.focus_term_btn,
            self.run_grep_btn, self.tail_btn, self.preview_btn,
        ]
        if hasattr(self, 'session_export_btn') and not self._running:
            widgets.append(self.session_export_btn)
        term = self._current_terminal()
        if term is not None:
            widgets.append(term)
        for w in widgets:
            if w is not None:
                try:
                    w.setEnabled(bool(connected))
                except Exception:
                    pass
        if self._running:
            self._sync_export_buttons()
        self._update_connect_button_text()
        self._refresh_exec_query_button()

    def _update_connect_button_text(self):
        zh = self.language == 'zh'
        if hasattr(self, 'connect_btn'):
            self.connect_btn.setText('连接本会话' if zh else 'Connect session')
            self.connect_btn.setToolTip(
                '仅连接当前终端标签的 SSH 会话' if zh else 'Connect SSH for the current terminal tab'
            )
        if hasattr(self, 'disconnect_btn'):
            self.disconnect_btn.setText('断开本会话' if zh else 'Disconnect session')
            self.disconnect_btn.setToolTip(
                '仅断开当前终端标签，不影响其它会话' if zh else 'Disconnect current tab only'
            )
        self._refresh_header_session_status()

    def _toggle_connect(self):
        # 兼容旧入口：已连接则断开，否则连接
        if self._session_client() is not None:
            self._disconnect_session()
        else:
            self._connect_session()

    def _rebuild_more_menu(self):
        if not hasattr(self, '_more_menu'):
            return
        zh = self.language == 'zh'
        self._more_menu.clear()
        self._more_menu.addAction(
            '设置' if zh else 'Settings',
            self._open_log_settings,
        )
        if hasattr(self, 'server_toggle_btn'):
            self._more_menu.addAction(
                '管理服务器' if zh else 'Manage servers',
                self._open_server_manage_dialog,
            )
        self._more_menu.addAction(
            '导出服务器连接…' if zh else 'Export SSH servers…',
            self._export_servers_quick,
        )
        self._more_menu.addAction(
            '导入服务器连接…' if zh else 'Import SSH servers…',
            self._import_servers_quick,
        )
        self._more_menu.addSeparator()
        self._more_menu.addAction(
            '新终端' if zh else 'New terminal',
            self._add_term_tab,
        )
        self._more_menu.addAction(
            '重置当前服务器指纹' if zh else 'Reset host fingerprint',
            self._reset_host_fingerprint,
        )
        self._more_menu.addAction(
            '清空终端显示' if zh else 'Clear terminal',
            lambda: self._current_terminal() and self._current_terminal().clear(),
        )
        if hasattr(self, 'more_btn'):
            self.more_btn.setText('更多操作' if zh else 'More')
            self.more_btn.setToolTip(
                '设置、服务器管理与终端辅助操作' if zh else 'Settings, servers, terminal helpers'
            )

    def _export_servers_quick(self):
        from ui.connection_transfer_dialog import open_export_connections_dialog
        open_export_connections_dialog(
            self,
            language=self.language,
            default_categories=('ssh_servers',),
        )

    def _import_servers_quick(self):
        from ui.connection_transfer_dialog import open_import_connections_dialog
        result = open_import_connections_dialog(
            self,
            language=self.language,
            preferred_categories=('ssh_servers',),
        )
        if result is not None and result.changed_categories:
            if 'ssh_servers' in result.changed_categories:
                self._reload_servers()
            other = result.changed_categories - {'ssh_servers'}
            if other:
                win = self.window()
                if hasattr(win, '_on_connections_imported'):
                    win._on_connections_imported(other)

    def _reset_host_fingerprint(self):
        """服务器重装/换密钥后，清除记录的主机指纹，下次连接重新信任。"""
        from tools.ops_ssh import forget_host_key
        zh = self.language == 'zh'
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if zh else 'Select a server')
            return
        host, port = str(server.get('host') or ''), int(server.get('port') or 22)
        if not confirm_action(
            self, '重置主机指纹' if zh else 'Reset fingerprint',
            (f'确认 {host}:{port} 是重装或更换了密钥？\n重置后下次连接会重新记录指纹。'
             if zh else f'Confirm {host}:{port} was reinstalled? The next connection will trust the new key.'),
            confirm_text='重置' if zh else 'Reset',
        ):
            return
        removed = forget_host_key(host, port)
        show_info(self, 'PengTools', ('已重置，下次连接将重新记录指纹' if removed else '该服务器还没有记录过指纹')
                  if zh else ('Reset done' if removed else 'No fingerprint recorded yet'))

    def _fill_terminal_from_last_cmd(self):
        """将最近一次预览/截取/看尾部生成的命令填入命令栏（不执行）。"""
        cmd = (getattr(self, '_last_fill_cmd', '') or '').strip()
        if not cmd:
            # 无缓存时仅聚焦输入框，避免与「执行」混淆
            if hasattr(self, 'cmd_input'):
                self.cmd_input.setFocus()
            return
        self._set_cmd_bar_text(cmd)
        if hasattr(self, 'cmd_input'):
            self.cmd_input.setFocus()

    def receive_command_from_library(self, command: str) -> bool:
        """接收来自「命令库」的命令并填入终端命令栏（绝不自动执行）。"""
        raw = str(command or '').strip()
        if not raw:
            return False
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith('#')]
        cmd = ' && '.join(lines) if len(lines) <= 2 else (lines[0] if lines else raw)
        if hasattr(self, 'log_workspaces'):
            self.log_workspaces.setCurrentIndex(0)
        if hasattr(self, '_set_work_mode'):
            self._set_work_mode('session', persist=False)
        self._set_last_fill_cmd(cmd)
        self._set_cmd_bar_text(cmd)
        zh = self.language == 'zh'
        if hasattr(self, 'toolbar_hint') and self.toolbar_hint is not None:
            self.toolbar_hint.setText(
                '已从命令库填入命令（未自动执行），请核对目标主机与参数后按回车执行'
                if zh else
                'Command filled from library (not executed yet); review host & params before running.'
            )
        return True

    def open_ai_workspace_with_prompt(self, prompt: str = '') -> bool:
        """切换到「AI 日志与系统排查」并预填问题上下文（不自动发送）。"""
        if hasattr(self, 'log_workspaces'):
            self.log_workspaces.setCurrentIndex(1)
        if getattr(self, 'log_analysis_workspace', None) is None:
            self._open_log_analysis(1)
        ws = getattr(self, 'log_analysis_workspace', None)
        if ws is None:
            return False
        text = str(prompt or '').strip()
        if text and hasattr(ws, 'input') and ws.input is not None:
            ws.input.setPlainText(text)
            ws.input.setFocus()
        return True

    def _disconnect_session(self):
        """只断开当前标签，不影响其它会话标签。"""
        zh = self.language == 'zh'
        sess = self._current_session()
        if sess is None:
            return
        idx = self.term_tabs.currentIndex()
        sess['disconnecting'] = True
        self._refresh_header_session_status()
        try:
            self._close_session_resources(sess)
            sess['remote_cwd'] = '/'
            sess['remote_entries'] = []
            if hasattr(self, 'remote_tree'):
                self.remote_tree.clear()
            if hasattr(self, 'path_edit'):
                self.path_edit.clear()
            self._set_session_connected(False)
            self._update_session_status_label(sess)
            if idx >= 0:
                self._apply_tab_chrome(idx, connected=False)
        finally:
            sess['disconnecting'] = False
        self._refresh_header_session_status()
        self._console_append('[本会话已断开，其它标签不受影响]' if zh else '[this tab disconnected only]')
        self._session_hint(f'会话 {idx + 1} 已断开' if zh else f'Session {idx + 1} disconnected')

    def _connect_session(self):
        zh = self.language == 'zh'
        if not paramiko_available():
            show_error(self, 'PengTools', '未安装 paramiko' if zh else 'paramiko missing')
            return
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if zh else 'Select a server')
            return
        if not server_has_credentials(server):
            show_warning(self, 'PengTools', '密码无效，请编辑服务器重新输入' if zh else 'Password missing')
            return
        if self._worker and self._worker.isRunning():
            # Single-flight by design: say why, do not pop a modal.
            self._session_hint('其他会话正在连接或文件操作进行中，请稍候' if zh
                               else 'Another session is busy; please wait')
            return
        if self._session_client() is not None:
            self._disconnect_session()

        connect_tab_index = self.term_tabs.currentIndex()  # display only
        connect_sess = self._current_session()
        if connect_sess is None:
            self._session_hint('请先选择或新建终端' if zh else 'Select a terminal first')
            return
        connect_id = str(connect_sess.get('session_id') or '')
        connect_gen = int(connect_sess.get('gen', 0)) + 1
        connect_sess['gen'] = connect_gen
        connect_sess['closed'] = False
        connect_sess['connecting'] = True
        self.session_status.setText('正在连接本会话…' if zh else 'Connecting this tab…')
        self._refresh_header_session_status()
        self._console_banner(
            f"会话{connect_tab_index + 1} 连接 {server.get('name')} ({server.get('host')}:{server.get('port')})"
        )

        timeout = 30
        if hasattr(self, 'timeout_spin'):
            try:
                timeout = min(45, max(5, int(self.timeout_spin.value())))
            except Exception:
                timeout = 30
        srv_label = str(server.get('name') or server.get('host') or '')
        connect_loading_token = self._start_bg_loading(
            f'正在连接服务器：{srv_label}…' if zh else f'Connecting: {srv_label}…',
        )

        def job():
            client = open_ssh_client(server, timeout_sec=timeout)
            home = remote_home_dir(client)
            start = str(server.get('default_log_path') or '').strip()
            if start:
                if not start.endswith('/'):
                    parent = parent_remote_path(start)
                    start_dir = parent if parent else home
                else:
                    start_dir = start.rstrip('/') or '/'
            else:
                start_dir = home
            try:
                entries = list_remote_dir(client, start_dir)
                cwd = start_dir
            except OpsSshError:
                entries = list_remote_dir(client, home)
                cwd = home
            return {
                'client': client, 'server': server, 'cwd': cwd,
                'entries': entries, 'home': home,
                'session_id': connect_id, 'gen': connect_gen,
            }

        worker = _Worker(job, self)
        self._worker_purpose = 'connect'
        self._worker = worker

        def ok(payload):
            sess = self._resolve_target_session(
                str(payload.get('session_id') or ''), int(payload.get('gen') or 0))
            if sess is None:
                # The terminal was closed or re-created while connecting: this
                # connection belongs to nobody, so release it instead of
                # attaching it to whatever tab happens to sit at that index.
                self._finish_bg_loading(connect_loading_token, ok=True)
                try:
                    close_ssh_client(payload.get('client'))
                except Exception:
                    pass
                if connect_sess is not None:
                    connect_sess['connecting'] = False
                self._refresh_header_session_status()
                self._session_hint('终端已关闭，本次连接已释放' if zh
                                   else 'Terminal closed; pending connection released')
                return
            sess['connecting'] = False
            try:
                tab_index = self._term_sessions.index(sess)
            except ValueError:
                self._finish_bg_loading(connect_loading_token, ok=True)
                try:
                    close_ssh_client(payload.get('client'))
                except Exception:
                    pass
                self._refresh_header_session_status()
                return
            term = sess.get('widget')
            # FinalShell/MobaXterm 式会话边界：SSH 连通不等于交互 PTY 就绪。
            # 先为“目标标签”申请并核验 PTY，成功后才提交会话状态并开放键盘输入。
            try:
                if term is None:
                    raise OpsSshError('终端控件不可用')
                term.attach_client(payload['client'])
                if not term.shell_alive:
                    raise OpsSshError('交互终端通道未就绪')
            except Exception as exc:
                self._finish_bg_loading(
                    connect_loading_token,
                    ok=False,
                    label='终端通道未就绪' if zh else 'Terminal not ready',
                )
                try:
                    if term is not None:
                        term.detach()
                except Exception:
                    pass
                try:
                    close_ssh_client(payload.get('client'))
                except Exception:
                    pass
                sess['client'] = None
                sess['connected'] = False
                sess['remote_entries'] = []
                self._refresh_header_session_status()
                if self.term_tabs.currentIndex() == tab_index:
                    self._set_session_connected(False)
                    self._update_session_status_label(sess)
                self._console_append(
                    f'[终端启动失败] {exc}；本标签未建立交互会话，请重试连接'
                )
                self._session_hint(f'会话 {tab_index + 1} 连接失败：终端通道未就绪'
                                   if zh else f'Session {tab_index + 1} failed: terminal not ready')
                return

            self._finish_bg_loading(
                connect_loading_token,
                ok=True,
                label='已连接服务器' if zh else 'Connected',
            )

            if sess.get('client') is not None and sess.get('client') is not payload['client']:
                try:
                    close_ssh_client(sess.get('client'))
                except Exception:
                    pass
            sess['client'] = payload['client']
            sess['server_id'] = payload['server'].get('id')
            sess['remote_cwd'] = payload['cwd']
            sess['remote_entries'] = payload.get('entries') or []
            sess['connected'] = True
            self._apply_tab_chrome(tab_index, connected=True)
            # Refresh regardless of which tab is active: the buttons must always
            # describe the terminal the user is looking at right now.
            self._refresh_header_session_status()
            self._session_hint(
                f"会话 {tab_index + 1} 已连接 {payload['server'].get('name')} ({payload['server'].get('host')})"
                if zh else
                f"Session {tab_index + 1} connected to {payload['server'].get('name')}")

            if self.term_tabs.currentIndex() == tab_index:
                self.path_edit.setText(sess['remote_cwd'])
                self._fill_remote_tree(sess['remote_entries'])
                self._refresh_service_combo(payload['server'])
                if payload['server'].get('default_log_path') and not self.log_path_edit.text().strip():
                    self.log_path_edit.setText(str(payload['server'].get('default_log_path')))
                    sess['log_path'] = str(payload['server'].get('default_log_path'))
                self._set_session_connected(True)
                self._update_session_status_label(sess)
                self._refresh_header_session_status()
                self._set_work_mode('session')
                self._refresh_log_file_combo()
                self._refresh_output_context()
                term.setFocus()
            else:
                view = getattr(term, 'view', None)
                if view is not None and hasattr(view, 'set_ui_active'):
                    view.set_ui_active(False)
            self._console_append(
                f"[OK] 会话{tab_index + 1} 已连接 {payload['server'].get('name')}，cwd {payload['cwd']}"
            )

        def fail(msg):
            self._finish_bg_loading(
                connect_loading_token,
                ok=False,
                label='SSH 连接失败' if zh else 'SSH connect failed',
            )
            sess = self._resolve_target_session(connect_id, connect_gen)
            # A stale failure must never touch a rebuilt terminal's state.
            if sess is not None:
                sess['connecting'] = False
                self._refresh_header_session_status()
            self.session_status.setText('连接失败' if zh else 'Failed')
            self._console_append(f'[ERROR] {msg}')
            self._update_connect_button_text()
            # A short, tab-scoped notice instead of a modal per attempt.
            self._session_hint(
                f'会话 {connect_tab_index + 1} 连接失败：{str(msg)[:80]}'
                if zh else
                f'Session {connect_tab_index + 1} failed: {str(msg)[:80]}')

        worker.ok.connect(ok)
        worker.fail.connect(fail)
        worker.finished.connect(self._on_worker_finished)
        worker.start()

    # ── 远端目录 ────────────────────────────────────────
    def _remote_entry_icon(self, entry: dict) -> QIcon:
        """零 COM 矢量文件分类图标，避免触发 Windows Shell 扩展探测。"""
        from ui.file_icons import file_type_icon
        return file_type_icon(
            str(entry.get('name') or entry.get('path') or ''),
            is_dir=bool(entry.get('is_dir')),
        )

    def _remote_entry_type_label(self, entry: dict) -> str:
        zh = self.language == 'zh'
        if entry.get('is_dir'):
            return '文件夹' if zh else 'Folder'
        name = str(entry.get('name') or '')
        ext = ''
        if '.' in name and not name.startswith('.'):
            ext = name.rsplit('.', 1)[-1].lower()
        if not ext:
            return '文件' if zh else 'File'
        # 常见日志/压缩类型友好名
        mapping = {
            'log': '日志' if zh else 'Log',
            'gz': '压缩包' if zh else 'Archive',
            'zip': '压缩包' if zh else 'Archive',
            'tar': '压缩包' if zh else 'Archive',
            'tgz': '压缩包' if zh else 'Archive',
            'txt': '文本' if zh else 'Text',
            'out': '输出' if zh else 'Output',
            'err': '错误日志' if zh else 'Error log',
            'json': 'JSON',
            'xml': 'XML',
            'conf': '配置' if zh else 'Config',
            'cfg': '配置' if zh else 'Config',
            'properties': '配置' if zh else 'Config',
            'yml': '配置' if zh else 'Config',
            'yaml': '配置' if zh else 'Config',
            'sh': '脚本' if zh else 'Script',
            'py': '脚本' if zh else 'Script',
            'jar': 'JAR',
            'war': 'WAR',
        }
        return mapping.get(ext, f'.{ext}')

    def _fill_remote_tree(self, entries: list[dict]):
        """填充远端目录：图标 + 名称/类型/大小/时间（对齐文件库观感）。"""
        self.remote_tree.clear()
        zh = self.language == 'zh'
        # 文件夹在前，再按名称排序
        ordered = sorted(
            list(entries or []),
            key=lambda e: (
                0 if e.get('is_dir') else 1,
                str(e.get('name') or '').casefold(),
            ),
        )
        blank = QIcon()
        for entry in ordered:
            name = str(entry.get('name') or '')
            is_dir = bool(entry.get('is_dir'))
            ftype = self._remote_entry_type_label(entry)
            size_text = '' if is_dir else str(entry.get('size_text') or '--')
            mtime_text = str(entry.get('mtime_text') or '')
            item = QTreeWidgetItem([name, ftype, size_text, mtime_text])
            item.setIcon(0, self._remote_entry_icon(entry))
            # 仅名称列带图标，其它列清空装饰（与文件库一致）
            for col in range(1, 4):
                item.setIcon(col, blank)
            item.setData(0, Qt.ItemDataRole.UserRole, entry)
            for col in range(4):
                item.setTextAlignment(
                    col, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                )
            path = str(entry.get('path') or name)
            tip = (
                f"{'文件夹' if is_dir else '文件'}：{name}\n"
                f"类型：{ftype}\n"
                f"路径：{path}"
            )
            if size_text:
                tip += f'\n大小：{size_text}'
            if mtime_text:
                tip += f'\n修改：{mtime_text}'
            for col in range(4):
                item.setToolTip(col, tip)
            # 文件夹加粗，更易扫读
            if is_dir:
                font = item.font(0)
                font.setBold(True)
                item.setFont(0, font)
            item.setSizeHint(0, QSize(0, 28))
            item.setChildIndicatorPolicy(
                QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator,
            )
            self.remote_tree.addTopLevelItem(item)
        # 不强制 ResizeToContents，保留用户拖拽的列宽；仅保证最小可读宽度
        try:
            if self.remote_tree.columnWidth(0) < 80:
                self.remote_tree.setColumnWidth(0, 140)
        except Exception:
            pass

    def _run_bg(
        self,
        fn,
        on_ok,
        busy_text: str = '',
        on_fail=None,
        *,
        immediate_loading: bool = False,
        on_loading_token=None,
    ):
        if self._worker and self._worker.isRunning():
            # 刷新日志列表失败时不弹窗打扰
            if on_fail is None:
                show_warning(self, 'PengTools', '请等待当前操作完成' if self.language == 'zh' else 'Busy')
            return
        if busy_text:
            self.session_status.setText(busy_text)
        loading_token = self._start_bg_loading(busy_text, immediate=immediate_loading) if busy_text else None
        if on_loading_token is not None:
            try:
                on_loading_token(loading_token)
            except Exception:
                pass
        worker = _Worker(fn, self)
        self._worker_purpose = 'file'
        self._worker = worker

        def _wrapped_ok(payload):
            self._finish_bg_loading(loading_token, ok=True)
            on_ok(payload)

        def _default_fail(msg):
            if not self._running:
                self._update_session_status_label()
            self._console_append(f'[ERROR] {msg}')
            show_warning(self, 'PengTools', msg)

        def _wrapped_fail(msg):
            self._finish_bg_loading(loading_token, ok=False, label=str(msg or '')[:36])
            (on_fail if on_fail is not None else _default_fail)(msg)

        worker.ok.connect(_wrapped_ok)
        worker.fail.connect(_wrapped_fail)
        worker.finished.connect(self._on_worker_finished)
        worker.start()
        # Must run after start(): QThread.isRunning() is still False before it,
        # so refreshing earlier would compute busy_other as idle and leave both
        # session buttons enabled for the whole run.
        self._refresh_header_session_status()

    def _refresh_remote_dir(self):
        if not self._client:
            return
        client = self._client
        cwd = self.path_edit.text().strip() or self._remote_cwd

        def job():
            return {'cwd': cwd, 'entries': list_remote_dir(client, cwd)}

        def ok(payload):
            self._remote_cwd = payload['cwd']
            self.path_edit.setText(self._remote_cwd)
            self._fill_remote_tree(payload['entries'])
            sess = self._current_session()
            if sess is not None:
                sess['remote_cwd'] = payload['cwd']
                sess['remote_entries'] = payload.get('entries') or []
            self._console_append(f'[ls] {self._remote_cwd}  ({len(payload["entries"])} 项)')
            self._update_session_status_label(sess)

        self._run_bg(job, ok, '正在列目录…' if self.language == 'zh' else 'Listing…')

    def _remote_goto_path(self):
        self._refresh_remote_dir()

    def _remote_go_up(self):
        self.path_edit.setText(parent_remote_path(self.path_edit.text().strip() or self._remote_cwd))
        self._refresh_remote_dir()

    def _remote_item_clicked(self, item, _col=0):
        """单击文件时预填路径到状态提示（不打断浏览）。"""
        entry = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, dict):
            return
        path = str(entry.get('path') or '')
        if path and hasattr(self, 'remote_hint'):
            zh = self.language == 'zh'
            kind = '目录' if entry.get('is_dir') else '文件'
            self.remote_hint.setText(
                f'已选中{kind}：{path}' if zh else f'Selected: {path}'
            )

    def _remote_item_activated(self, item, _col=0):
        entry = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, dict):
            return
        if entry.get('is_dir'):
            self.path_edit.setText(entry.get('path') or '')
            self._refresh_remote_dir()
        else:
            path = entry.get('path') or ''
            # 文件：目录填父路径，下拉选中该文件
            parent = path.rsplit('/', 1)[0] if '/' in path else path
            name = path.rsplit('/', 1)[-1]
            self.log_path_edit.setText(parent or path)
            self.export_log_path.setText(path)
            self._console_append(f'[选中文件] {path}')
            if hasattr(self, 'remote_hint'):
                self.remote_hint.setText(
                    f'已选中日志文件：{path}' if self.language == 'zh' else f'Log file: {path}'
                )
            # 先选中该文件，再后台刷新完整列表（保持 prefer）
            self._set_log_file_combo_items([{
                'name': name, 'path': path,
                'size': int(entry.get('size') or 0),
                'mtime_text': str(entry.get('mtime_text') or ''),
                'size_text': str(entry.get('size_text') or ''),
            }], prefer_path=path)
            self._refresh_log_file_combo()

    def _use_selected_as_log_path(self):
        item = self.remote_tree.currentItem()
        entry = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        prefer_file = ''
        if isinstance(entry, dict):
            path = entry.get('path') or ''
            if entry.get('is_dir'):
                # 绑定目录
                prefer_file = ''
            else:
                # 绑定到父目录，文件进下拉
                prefer_file = path
                path = path.rsplit('/', 1)[0] if '/' in path else path
            if entry.get('is_dir') and not path:
                path = self.path_edit.text().strip()
        else:
            path = self.path_edit.text().strip()
        if not path:
            show_warning(self, 'PengTools', '请先选择文件或目录' if self.language == 'zh' else 'Select a path')
            return
        self.log_path_edit.setText(path)
        self.export_log_path.setText(prefer_file or path)
        self._console_append(
            f'[日志目录] {path}' if not prefer_file else f'[日志文件] {prefer_file}'
        )
        if hasattr(self, 'remote_hint'):
            self.remote_hint.setText(
                (f'已绑定目录：{path}，请在「日志文件」下拉选择' if not prefer_file else f'已选用：{prefer_file}')
                if self.language == 'zh' else
                f'Bound: {prefer_file or path}'
            )
        self._refresh_log_file_combo()
        if prefer_file and hasattr(self, 'log_file_combo'):
            idx = self.log_file_combo.findData(prefer_file)
            if idx >= 0:
                self.log_file_combo.setCurrentIndex(idx)
            else:
                name = prefer_file.rsplit('/', 1)[-1]
                self.log_file_combo.insertItem(0, name, prefer_file)
                self.log_file_combo.setCurrentIndex(0)

    def _selected_remote_entry(self) -> dict | None:
        item = self.remote_tree.currentItem() if hasattr(self, 'remote_tree') else None
        entry = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        return entry if isinstance(entry, dict) else None

    def _remote_tree_menu(self, pos):
        item = self.remote_tree.itemAt(pos)
        if item is not None:
            self.remote_tree.setCurrentItem(item)
        zh = self.language == 'zh'
        menu = QMenu(self)
        download_action = menu.addAction('下载' if zh else 'Download')
        use_action = menu.addAction('选用' if zh else 'Use')
        chosen = menu.exec(self.remote_tree.viewport().mapToGlobal(pos))
        if chosen is download_action:
            self._download_selected_remote()
        elif chosen is use_action:
            self._use_selected_as_log_path()

    def _download_selected_remote(self):
        """把远端列表里选中的文件 SFTP 分块下载到本机，独立后台线程运行，展示实时进度条并支持取消。"""
        zh = self.language == 'zh'
        if not self._client:
            show_warning(self, 'PengTools', '请先连接服务器' if zh else 'Connect first')
            return
        if getattr(self, '_downloading', False):
            show_warning(
                self, 'PengTools',
                '当前已有文件正在下载，请等待完成或先点击下方进度条的「取消」。'
                if zh else
                'A download is already in progress. Wait or click Cancel on the progress bar.',
            )
            return
        entry = self._selected_remote_entry()
        if entry is None:
            show_warning(self, 'PengTools', '请先选择要下载的文件' if zh else 'Select a file')
            return
        if entry.get('is_dir'):
            show_warning(
                self, 'PengTools',
                '这是文件夹，请双击进入后选择文件再下载' if zh else 'Open the folder and select a file',
            )
            return
        remote = str(entry.get('path') or '').strip()
        if not remote:
            show_warning(self, 'PengTools', '文件路径为空' if zh else 'Empty path')
            return
        try:
            remote_size = int(entry.get('size') or 0)
        except (TypeError, ValueError):
            remote_size = 0
        if remote_size >= _DOWNLOAD_LARGE_WARN_BYTES:
            size_mb = remote_size / (1024 * 1024)
            if not confirm_action(
                self,
                '下载较大文件' if zh else 'Download large file',
                (
                    f'远端文件约 {size_mb:.1f} MB，整文件下载耗时较长，下载过程可查看进度条并随时取消。\n'
                    '如果只需要查关键字，建议直接用「导出」流式截取。\n\n确认继续整文件下载？'
                    if zh else
                    f'The remote file is ~{size_mb:.1f} MB. You can track progress and cancel anytime.\nContinue?'
                ),
                confirm_text='继续下载' if zh else 'Download',
                danger=False,
            ):
                return
        name = safe_download_filename(str(entry.get('name') or remote))
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        fallback_dir = self.export_dir_edit.text().strip() if hasattr(self, 'export_dir_edit') else ''
        start_dir = get_dialog_start_dir('ops_log_export_dir', fallback_dir)
        start = os.path.join(start_dir, name) if start_dir else name
        local, _selected = get_save_file_name(
            self,
            '下载到本机' if zh else 'Download to',
            start,
            '所有文件 (*.*)' if zh else 'All files (*)',
            language=self.language,
        )
        if not local:
            return
        remember_dialog_path('ops_log_export_dir', local, is_directory=False)
        client = self._client
        cap = self._capture_settings()
        io_timeout = max(30, min(120, int(cap.get('timeout_sec') or 60)))
        self._download_gen += 1
        dl_gen = self._download_gen
        cancel_event = threading.Event()
        self._downloading = True
        self._download_cancel_event = cancel_event
        with self._download_handles_lock:
            self._download_handles.clear()
        self._download_owner_client = client
        self._download_started_at = time.monotonic()
        self._download_last_sample = (self._download_started_at, 0)
        self._download_speed_bps = 0.0
        self._download_target_name = name
        self._download_saved_path = local
        self._download_remote_path = remote
        self._download_loading_token = None
        if hasattr(self, 'download_progress_box'):
            self.download_title_label.setText(f'正在下载 · {name}' if zh else f'Downloading · {name}')
            self.download_title_label.setToolTip(f'{remote} -> {local}')
            if remote_size > 0:
                self.download_progress_bar.setRange(0, 100)
                self.download_progress_bar.setValue(0)
                self.download_pct_label.setText('0%')
                self.download_meta_label.setText(
                    f'0 B / {self._format_progress_bytes(remote_size)} · 正在建立 SFTP 传输…'
                    if zh else
                    f'0 B / {self._format_progress_bytes(remote_size)} · Starting SFTP…'
                )
            else:
                self.download_progress_bar.setRange(0, 0)
                self.download_pct_label.setText('…')
                self.download_meta_label.setText('正在建立 SFTP 传输…' if zh else 'Starting SFTP…')
            self.download_action_btn.setText('取消' if zh else 'Cancel')
            self.download_action_btn.setEnabled(True)
            self.download_action_btn.show()
            self.download_close_btn.hide()
            self.download_progress_box.show()
        self._console_append(f'[下载] 开始下载 {remote} -> {local}')
        bridge = self._bridge

        def _track_handle(handle: object) -> None:
            if handle is None:
                return
            should_close = False
            with self._download_handles_lock:
                if cancel_event.is_set() or dl_gen != self._download_gen:
                    should_close = True
                else:
                    self._download_handles.append(handle)
            if should_close:
                self._close_single_handle(handle)

        def _dl_run():
            try:
                payload = download_remote_file(
                    client,
                    remote,
                    local,
                    on_progress=lambda done, total: bridge.download_progress.emit(dl_gen, done, total),
                    cancel_event=cancel_event,
                    timeout_sec=io_timeout,
                    on_handle=_track_handle,
                )
                bridge.download_finished.emit(dl_gen, payload)
            except OpsDownloadCancelled as exc:
                bridge.download_failed.emit(dl_gen, str(exc) or '已取消下载', True)
            except OpsSshError as exc:
                bridge.download_failed.emit(dl_gen, str(exc), cancel_event.is_set())
            except Exception as exc:
                bridge.download_failed.emit(dl_gen, str(exc) or exc.__class__.__name__, cancel_event.is_set())

        threading.Thread(
            target=_dl_run,
            name=f'ops-sftp-download-{dl_gen}',
            daemon=True,
        ).start()

    # ── 会话命令 / 截取（发到交互终端，实时刷） ─────────
    def _run_console_command(self):
        """兼容：把快捷命令行发到当前会话 PTY。"""
        term = self._current_terminal()
        if term is None or not getattr(term, 'shell_alive', False):
            show_warning(self, 'PengTools', '请先连接服务器' if self.language == 'zh' else 'Connect first')
            return
        cmd = self.cmd_edit.text().strip()
        if not cmd:
            return
        self.cmd_edit.clear()
        term.setFocus()
        term.send_command_line(cmd)

    def _sync_keyword_to_export(self, text=''):
        if not hasattr(self, 'export_keyword'):
            return
        if self.export_keyword.hasFocus():
            return
        self.export_keyword.blockSignals(True)
        self.export_keyword.setText(text)
        self.export_keyword.blockSignals(False)

    def _session_keywords(self) -> tuple[str, list[str]]:
        raw = self.keyword_edit.text().strip()
        primary, extras = parse_keywords(raw)
        # 兼容旧「也包含」隐藏字段
        if hasattr(self, 'extra_edit') and self.extra_edit.isVisible():
            extras = list(dict.fromkeys([*extras, *split_extra_keywords(self.extra_edit.toPlainText())]))
        return primary, extras

    def _preview_on_console(self):
        try:
            cap = self._capture_settings()
            primary, extras = self._session_keywords()
            cmd = build_remote_grep_command(
                self._effective_log_path(),
                primary,
                extras,
                context_lines=int(cap.get('context_lines') or 20),
                case_insensitive=bool(cap.get('case_insensitive', True)),
            )
            self._set_last_fill_cmd(cmd)
            self._console_append(f'[预览] {cmd}')
            term = self._current_terminal()
            if term is not None:
                term.setFocus()
        except OpsSshError as exc:
            show_warning(self, 'PengTools', str(exc))

    def _run_grep_on_session(self):
        term = self._current_terminal()
        if term is None or not getattr(term, 'shell_alive', False):
            show_warning(self, 'PengTools', '请先连接服务器' if self.language == 'zh' else 'Connect first')
            return
        log_path = self._effective_log_path()
        try:
            cap = self._capture_settings()
            primary, extras = self._session_keywords()
            if hasattr(self, 'context_spin'):
                try:
                    cap['context_lines'] = int(self.context_spin.value())
                except Exception:
                    pass
            cmd = build_remote_grep_command(
                log_path,
                primary,
                extras,
                context_lines=int(cap.get('context_lines') or 20),
                case_insensitive=bool(cap.get('case_insensitive', True)),
            )
        except OpsSshError as exc:
            show_warning(self, 'PengTools', str(exc))
            return
        self._set_last_fill_cmd(cmd)
        cur_sid = str((self._current_server() or {}).get('id') or '')
        file_size = self._lookup_log_file_size(cur_sid, log_path)
        self._start_term_grep_wait(term, log_path, file_size)
        self._session_hint(
            '已在终端开始检索日志，输出实时回显（Ctrl+C 可中断）'
            if self.language == 'zh' else
            'Log grep sent to terminal (Ctrl+C to stop)'
        )
        term.setFocus()
        # 打进当前会话，不要误写到第一个标签页
        term.send_command_line(cmd)

    def _run_tail_on_session(self):
        term = self._current_terminal()
        if term is None or not getattr(term, 'shell_alive', False):
            show_warning(self, 'PengTools', '请先连接服务器' if self.language == 'zh' else 'Connect first')
            return
        path = self._effective_log_path()
        if not path:
            show_warning(
                self, 'PengTools',
                '请填写日志目录并在「日志文件」中选择具体文件' if self.language == 'zh' else 'Select a log file',
            )
            return
        n = int(self._capture_settings().get('tail_lines') or 100)
        import shlex
        # 默认看尾部；若需要实时跟踪可在终端手输 tail -f
        cmd = f'tail -n {int(n)} -- {shlex.quote(path)}'
        self._set_last_fill_cmd(cmd)
        self._session_hint(
            f'已在终端读取末尾 {int(n)} 行日志'
            if self.language == 'zh' else
            f'Tailing last {int(n)} lines in terminal'
        )
        term.setFocus()
        term.send_command_line(cmd)

    # ── 批量导出 ────────────────────────────────────────
    def _fill_export_tree(self):
        tree = self.export_server_list
        tree.blockSignals(True)
        tree.clear()
        names = category_name_map(self._categories)
        export_servers = sorted(
            self._servers,
            key=lambda s: (
                names.get(s.get('category_id') or UNCATEGORIZED_ID, ''),
                (s.get('name') or '').casefold(),
            ),
        )
        last_cid = object()
        cat_item = None
        for server in export_servers:
            cid = server.get('category_id') or UNCATEGORIZED_ID
            if cid != last_cid:
                cat_item = QTreeWidgetItem([f"—— {names.get(cid, DEFAULT_CATEGORY_NAME)} ——"])
                cat_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                cat_item.setData(0, Qt.ItemDataRole.UserRole, f'__cat__:{cid}')
                font = cat_item.font(0)
                font.setBold(True)
                cat_item.setFont(0, font)
                tree.addTopLevelItem(cat_item)
                last_cid = cid
            parent = cat_item if cat_item is not None else tree.invisibleRootItem()
            host_addr = str(server.get('host') or '')
            port = server.get('port')
            if port and str(port) not in ('22', ''):
                host_addr = f'{host_addr}:{port}'
            host = QTreeWidgetItem([
                self._server_label(server, with_category=False),
                host_addr,
                '',
            ])
            host.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            host.setCheckState(0, Qt.CheckState.Checked if server.get('enabled', True) else Qt.CheckState.Unchecked)
            host.setData(0, Qt.ItemDataRole.UserRole, {'type': 'server', 'server_id': server.get('id')})
            host.setToolTip(0, self._server_label(server, with_category=True))
            host.setToolTip(1, host_addr)
            if cat_item is not None:
                cat_item.addChild(host)
            else:
                tree.addTopLevelItem(host)
            services = server_services(server, only_enabled=False)
            if not services:
                p = primary_log_path(server)
                if p:
                    services = [{'id': 'default', 'name': '默认', 'log_path': p, 'enabled': True}]
            for svc in services:
                path = str(svc.get('log_path') or '').strip()
                svc_name = str(svc.get('name') or '服务')
                file_hint = '右键指定' if self.language == 'zh' else 'Right-click'
                child = QTreeWidgetItem([svc_name, path or ('（未配置路径）' if self.language == 'zh' else '(no path)'), file_hint])
                child.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                on = bool(svc.get('enabled', True)) and bool(path)
                child.setCheckState(0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
                child.setData(0, Qt.ItemDataRole.UserRole, {
                    'type': 'service',
                    'server_id': server.get('id'),
                    'service_id': svc.get('id'),
                    'job_key': make_job_key(str(server.get('id') or ''), str(svc.get('id') or '')),
                    'log_path': path,
                    'override_log_path': '',
                })
                tip = f'{svc_name}\n{path}' if path else svc_name
                child.setToolTip(0, tip)
                child.setToolTip(1, path or '')
                child.setToolTip(2, '右键选择具体日志文件' if self.language == 'zh' else 'Right-click to pick file')
                if not path:
                    child.setDisabled(True)
                host.addChild(child)
            host.setExpanded(True)
            if cat_item is not None:
                cat_item.setExpanded(True)
        tree.blockSignals(False)
        self._refresh_export_selection()
        try:
            tree.resizeColumnToContents(0)
            name_w = tree.columnWidth(0)
            tree.setColumnWidth(0, min(max(name_w, 160), 260))
            if tree.columnWidth(2) < 110:
                tree.setColumnWidth(2, 140)
        except Exception:
            pass

    def _on_export_tree_item_changed(self, item, column):
        if column != 0 or item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        node_type = data.get('type')
        tree = self.export_server_list
        if node_type == 'server':
            state = item.checkState(0)
            if state == Qt.CheckState.PartiallyChecked:
                return
            tree.blockSignals(True)
            for i in range(item.childCount()):
                ch = item.child(i)
                if ch is None or not (ch.flags() & Qt.ItemFlag.ItemIsEnabled):
                    continue
                if ch.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    ch.setCheckState(0, state)
            tree.blockSignals(False)
        elif node_type == 'service':
            parent = item.parent()
            if parent is None:
                return
            total = 0
            checked = 0
            for i in range(parent.childCount()):
                ch = parent.child(i)
                if ch is not None and (ch.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                    total += 1
                    if ch.checkState(0) == Qt.CheckState.Checked:
                        checked += 1
            if total > 0:
                if checked == 0:
                    p_state = Qt.CheckState.Unchecked
                elif checked == total:
                    p_state = Qt.CheckState.Checked
                else:
                    p_state = Qt.CheckState.PartiallyChecked
                tree.blockSignals(True)
                parent.setCheckState(0, p_state)
                tree.blockSignals(False)

    def _on_export_tree_context_menu(self, pos):
        """导出树右键菜单：选择/清除指定日志文件。"""
        zh = self.language == 'zh'
        item = self.export_server_list.itemAt(pos)
        if not item:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict) or data.get('type') != 'service':
            return
        has_override = bool(data.get('override_log_path'))
        menu = QMenu(self)
        act_pick = menu.addAction('选择日志文件…' if zh else 'Pick log file…')
        act_clear = None
        if has_override:
            act_clear = menu.addAction('清除指定文件' if zh else 'Clear override')
        action = menu.exec(self.export_server_list.viewport().mapToGlobal(pos))
        if action is None:
            return
        if action == act_pick:
            self._pick_remote_log_file(item, data)
        elif act_clear is not None and action == act_clear:
            self._clear_remote_log_override(item, data)

    def _find_server_by_id(self, sid: str) -> dict | None:
        for s in self._servers:
            if s.get('id') == sid:
                return s
        return None

    def _get_ssh_client_for_server(self, server: dict):
        """优先复用已连终端会话的 client；无则临时连接。返回 (client, is_temporary)。"""
        sid = str(server.get('id') or '')
        for sess in getattr(self, '_term_sessions', []) or []:
            if sess.get('server_id') == sid and sess.get('client') is not None:
                return sess['client'], False
        client = open_ssh_client(server, timeout_sec=30)
        return client, True

    def _find_export_service_item(self, job_key: str):
        """按稳定 job_key 查找导出树服务节点，避免异步回调操作失效 item。"""
        if not job_key or not hasattr(self, 'export_server_list'):
            return None

        def _walk(node):
            for i in range(node.childCount()):
                ch = node.child(i)
                d = ch.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(d, dict) and d.get('type') == 'service' and str(d.get('job_key') or '') == job_key:
                    return ch, d
                found = _walk(ch)
                if found is not None:
                    return found
            return None

        return _walk(self.export_server_list.invisibleRootItem())

    def _pick_remote_log_file(self, item, data):
        """后台连接服务器列出候选日志文件，避免在 UI 主线程同步卡死。"""
        zh = self.language == 'zh'
        if self._pick_log_worker is not None and self._pick_log_worker.isRunning():
            show_warning(self, 'PengTools', '正在获取日志文件列表，请稍候…' if zh else 'Listing log files…')
            return
        server = self._find_server_by_id(str(data.get('server_id') or ''))
        if not server:
            show_warning(self, 'PengTools', '未找到服务器信息' if zh else 'Server not found')
            return
        if not server_has_credentials(server):
            show_warning(self, 'PengTools', '请先编辑服务器并保存密码' if zh else 'Save password first')
            return
        log_path = str(data.get('log_path') or '').strip()
        if not log_path:
            show_warning(self, 'PengTools', '该服务未配置日志路径' if zh else 'No log path')
            return
        job_key = str(data.get('job_key') or '')
        server_snapshot = dict(server)
        self.status_label.setText('正在后台获取日志文件列表…' if zh else 'Listing log files…')
        pick_loading_token = self._start_bg_loading(
            '正在读取远端日志文件列表…' if zh else 'Listing remote log files…',
        )

        def _list_job():
            client = open_ssh_client(server_snapshot, timeout_sec=30)
            try:
                return list_remote_log_files(client, log_path)
            finally:
                close_ssh_client(client)

        def _on_listed(files):
            self._finish_bg_loading(pick_loading_token, ok=True)
            self.status_label.setText('')
            if not files:
                show_warning(self, 'PengTools', '该路径下没有日志文件' if zh else 'No log files')
                return
            labels = []
            for f in files:
                name = str(f.get('name') or '')
                mt = str(f.get('mtime_text') or '')
                sz = str(f.get('size_text') or '')
                labels.append(f'{name}  ({mt}  {sz})' if mt or sz else name)
            label, ok = QInputDialog.getItem(
                self,
                '选择日志文件' if zh else 'Pick log file',
                f'{server_snapshot.get("name")} — {log_path}',
                labels,
                0,
                False,
            )
            if not ok or not label:
                return
            idx = labels.index(label) if label in labels else 0
            chosen = files[idx]
            chosen_path = str(chosen.get('path') or '')
            if not chosen_path:
                return
            found = self._find_export_service_item(job_key)
            if found is None:
                return
            target_item, target_data = found
            target_data['override_log_path'] = chosen_path
            try:
                chosen_size = max(0, int(chosen.get('size') or 0))
            except (TypeError, ValueError):
                chosen_size = 0
            if chosen_size > 0:
                self._remember_log_file_size(str(server_snapshot.get('id') or ''), chosen_path, chosen_size)
            target_item.setData(0, Qt.ItemDataRole.UserRole, target_data)
            target_item.setText(2, str(chosen.get('name') or chosen_path))
            target_item.setToolTip(2, chosen_path)

        def _on_failed(msg: str):
            self._finish_bg_loading(pick_loading_token, ok=False, label=str(msg or '')[:36])
            self.status_label.setText('')
            show_error(self, 'PengTools', str(msg or ('获取文件列表失败' if zh else 'List failed')))

        def _on_done():
            w = self._pick_log_worker
            self._pick_log_worker = None
            if w is not None:
                w.deleteLater()

        worker = _Worker(_list_job, self)
        self._pick_log_worker = worker
        worker.ok.connect(_on_listed)
        worker.fail.connect(_on_failed)
        worker.finished.connect(_on_done)
        worker.start()

    def _clear_remote_log_override(self, item, data):
        """清除服务项的指定文件覆盖，恢复默认（取最新 .log）。"""
        zh = self.language == 'zh'
        data['override_log_path'] = ''
        item.setData(0, Qt.ItemDataRole.UserRole, data)
        item.setText(2, '右键指定' if zh else 'Right-click')
        item.setToolTip(2, '右键选择具体日志文件' if zh else 'Right-click to pick file')

    def _set_all_checked(self, checked: bool):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        tree = self.export_server_list
        tree.blockSignals(True)

        def walk(node):
            for i in range(node.childCount()):
                ch = node.child(i)
                if ch.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    ch.setCheckState(0, state)
                walk(ch)

        walk(tree.invisibleRootItem())
        tree.blockSignals(False)
        self._refresh_export_selection()

    def _selected_export_keys(self) -> set[str]:
        keys: set[str] = set()
        tree = self.export_server_list

        def walk(node):
            for i in range(node.childCount()):
                ch = node.child(i)
                data = ch.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(data, dict) and data.get('type') == 'service':
                    if ch.checkState(0) == Qt.CheckState.Checked and data.get('job_key'):
                        keys.add(str(data['job_key']))
                walk(ch)

        walk(tree.invisibleRootItem())
        return keys

    def _sync_export_buttons(self):
        """统一同步会话导出与多机截取按钮文案及可用态（运行中支持一键取消）。"""
        zh = self.language == 'zh'
        running = bool(getattr(self, '_running', False))
        cancelling = running and bool(getattr(self, '_export_cancel_requested', False))
        if hasattr(self, 'session_export_btn'):
            if cancelling:
                self.session_export_btn.setText('正在取消…' if zh else 'Cancelling…')
                self.session_export_btn.setEnabled(False)
            elif running:
                self.session_export_btn.setText('取消导出' if zh else 'Cancel')
                self.session_export_btn.setEnabled(True)
            else:
                self.session_export_btn.setText('导出' if zh else 'Export')
                sess = self._current_session() if hasattr(self, '_current_session') else None
                connected = bool(sess and sess.get('client') and sess.get('connected'))
                self.session_export_btn.setEnabled(connected)
        if hasattr(self, 'export_btn'):
            if cancelling:
                self.export_btn.setText('正在取消…' if zh else 'Cancelling…')
                self.export_btn.setEnabled(False)
            elif running:
                self.export_btn.setText('取消截取' if zh else 'Cancel')
                self.export_btn.setEnabled(True)
            else:
                self.export_btn.setEnabled(True)

    def _cancel_export(self):
        """向正在运行的后台日志导出发送取消信号。"""
        if not self._running or self._export_cancel_requested:
            return
        zh = self.language == 'zh'
        self._export_cancel_requested = True
        ev = self._export_cancel_event
        if ev is not None:
            ev.set()
        msg = '正在取消导出…' if zh else 'Cancelling export…'
        self.status_label.setText(msg)
        self.session_status.setText(msg)
        self._session_hint(msg)
        self._update_export_loading_label(msg)
        if hasattr(self, 'session_capture_box') and self._session_capture_mode == 'export':
            self.session_capture_label.setText(msg)
            self.session_capture_action_btn.setEnabled(False)
        if hasattr(self, 'batch_progress_box') and self.batch_progress_box.isVisible():
            self.batch_progress_label.setText(msg)
            self.batch_cancel_btn.setEnabled(False)
        self._sync_export_buttons()

    def _refresh_export_selection(self, *_args):
        """左侧已选计数 + 主按钮文案「开始截取 · N 个目标」。"""
        if not hasattr(self, 'export_btn'):
            return
        zh = self.language == 'zh'
        try:
            count = len(self._selected_export_keys())
        except Exception:
            count = 0
        if getattr(self, '_running', False):
            self._sync_export_buttons()
        elif count:
            self.export_btn.setText(f'开始截取 · {count} 个目标' if zh else f'Capture · {count} targets')
            self.export_btn.setEnabled(True)
        else:
            self.export_btn.setText('开始截取' if zh else 'Start capture')
            self.export_btn.setEnabled(True)
        if hasattr(self, 'export_selected_label'):
            self.export_selected_label.setText(f'已选 {count}' if zh else f'{count} selected')

    def _result_row_path(self, row: int) -> str:
        item = self.result_table.item(row, 4) if row >= 0 else None
        path = item.data(Qt.ItemDataRole.UserRole) if item is not None else ''
        return str(path or '')

    def _preview_result_row(self, row: int):
        """右侧预览选中结果的截取内容，折短超大单行报文防排版卡死，并高亮关键字与置顶首个业务异常栈帧。"""
        zh = self.language == 'zh'
        path = self._result_row_path(row)
        if not path or not os.path.isfile(path):
            self.result_preview.clear()
            if hasattr(self, 'stack_pin_banner'):
                self.stack_pin_banner.hide()
                self._pinned_stack_summary = ''
            msg_item = self.result_table.item(row, 2) if row >= 0 else None
            self.preview_title.setText(msg_item.text() if msg_item is not None else '')
            return
        limit = _PREVIEW_MAX_BYTES
        try:
            with open(path, 'rb') as stream:
                raw = stream.read(limit + 1)
        except OSError as exc:
            self.result_preview.setPlainText(str(exc))
            if hasattr(self, 'stack_pin_banner'):
                self.stack_pin_banner.hide()
            return
        truncated = len(raw) > limit
        text = raw[:limit].decode('utf-8', errors='replace')
        raw_lines = text.splitlines()
        line_count = len(raw_lines)
        folded_lines = 0
        clipped_lines = False
        if line_count > _PREVIEW_MAX_LINES:
            raw_lines = raw_lines[:_PREVIEW_MAX_LINES]
            clipped_lines = True
        safe_lines: list[str] = []
        for line in raw_lines:
            if len(line) > _PREVIEW_MAX_LINE_CHARS:
                folded_lines += 1
                note = (
                    f' … [单行共 {len(line)} 字符，预览已折叠，双击打开本地文件查看完整报文]'
                    if zh else
                    f' … [line length {len(line)} chars folded; double-click to open full file]'
                )
                safe_lines.append(line[:_PREVIEW_MAX_LINE_CHARS] + note)
            else:
                safe_lines.append(line)
        display_text = '\n'.join(safe_lines)
        self.result_preview.setPlainText(display_text)
        name = os.path.basename(path)
        notes: list[str] = []
        if truncated:
            notes.append('仅预览前 256KB' if zh else 'first 256KB')
        if clipped_lines:
            notes.append(f'仅展示前 {_PREVIEW_MAX_LINES} 行' if zh else f'first {_PREVIEW_MAX_LINES} lines')
        if folded_lines:
            notes.append(f'已折叠 {folded_lines} 条超长报文行' if zh else f'{folded_lines} long line(s) folded')
        if notes:
            hint = ('；双击打开本地完整文件' if zh else '; double-click to open full file')
            suffix = f"（{' · '.join(notes)}{hint}）" if zh else f" ({' · '.join(notes)}{hint})"
        else:
            suffix = ''
        self.preview_title.setText(
            f'{name} · {line_count} 行{suffix}' if zh else f'{name} · {line_count} lines{suffix}'
        )
        self._update_stack_pin_banner(text)
        self._highlight_preview_terms()

    def _update_stack_pin_banner(self, text: str):
        if not hasattr(self, 'stack_pin_banner'):
            return
        sample = str(text or '')[:65536]
        if ('Exception' not in sample and 'Error' not in sample and 'Throwable' not in sample) or '\tat ' not in sample and '  at ' not in sample:
            self.stack_pin_banner.hide()
            self._pinned_stack_summary = ''
            return
        try:
            from tools.text_dev_helpers import extract_java_stack
            info = extract_java_stack(sample)
        except Exception:
            self.stack_pin_banner.hide()
            self._pinned_stack_summary = ''
            return
        exc_name = str(info.get('first_exception') or '').strip()
        exc_msg = str(info.get('first_message') or '').strip()
        biz_at = str(info.get('first_business_at') or '').strip()
        if not exc_name and not biz_at:
            self.stack_pin_banner.hide()
            self._pinned_stack_summary = ''
            return
        head = f'{exc_name}: {exc_msg[:80]}' if exc_name and exc_msg else (exc_name or 'Java 异常')
        pin_text = f'📍 业务首帧定位：{head}' + (f'\n    ↳ {biz_at}' if biz_at else '')
        self._pinned_stack_summary = str(info.get('summary') or pin_text)
        self.stack_pin_label.setText(pin_text)
        self.stack_pin_banner.show()

    def _copy_pinned_stack_frame(self):
        from PyQt6.QtWidgets import QApplication
        if self._pinned_stack_summary:
            QApplication.clipboard().setText(self._pinned_stack_summary)

    def _reload_log_presets_combo(self, presets=None, select_id: str = ''):
        if not hasattr(self, 'preset_combo'):
            return
        zh = self.language == 'zh'
        items = list(presets) if isinstance(presets, list) else list(load_log_settings().get('presets') or [])
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem(
            '选择单号排障预设（自动勾选集群与上下文）…' if zh else 'Select log preset…',
            None,
        )
        sel_idx = 0
        for idx, p in enumerate(items, 1):
            n_targets = len(p.get('selected_keys') or [])
            self.preset_combo.addItem(f"{p.get('name')}（{n_targets} 路）", p)
            if select_id and p.get('id') == select_id:
                sel_idx = idx
        self.preset_combo.setCurrentIndex(sel_idx)
        self.preset_combo.blockSignals(False)
        if hasattr(self, 'del_preset_btn'):
            self.del_preset_btn.setEnabled(sel_idx > 0)

    def _on_log_preset_selected(self, index: int):
        if not hasattr(self, 'preset_combo'):
            return
        preset = self.preset_combo.itemData(index)
        if hasattr(self, 'del_preset_btn'):
            self.del_preset_btn.setEnabled(isinstance(preset, dict))
        if not isinstance(preset, dict):
            return
        wanted = set(preset.get('selected_keys') or [])
        tree = self.export_server_list
        tree.blockSignals(True)

        def _apply_node(node):
            for i in range(node.childCount()):
                ch = node.child(i)
                data = ch.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(data, dict) and data.get('type') == 'service':
                    jk = str(data.get('job_key') or '')
                    if ch.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                        ch.setCheckState(0, Qt.CheckState.Checked if jk in wanted else Qt.CheckState.Unchecked)
                _apply_node(ch)
                if isinstance(data, dict) and data.get('type') == 'server':
                    total = sum(1 for k in range(ch.childCount()) if ch.child(k).flags() & Qt.ItemFlag.ItemIsUserCheckable)
                    checked = sum(1 for k in range(ch.childCount()) if ch.child(k).checkState(0) == Qt.CheckState.Checked)
                    if total > 0:
                        ch.setCheckState(
                            0,
                            Qt.CheckState.Unchecked if checked == 0 else (
                                Qt.CheckState.Checked if checked == total else Qt.CheckState.PartiallyChecked
                            ),
                        )

        _apply_node(tree.invisibleRootItem())
        tree.blockSignals(False)
        self._refresh_export_selection()
        if hasattr(self, 'export_context'):
            self.export_context.setValue(int(preset.get('context_lines') or 20))
        self.export_keyword.setPlaceholderText(
            f"已套用「{preset.get('name')}」：直接粘贴业务单号 / TraceId 回车即刻捞日志"
            if self.language == 'zh' else
            f"Preset [{preset.get('name')}]: paste TraceId / OrderNo and press Enter"
        )
        self.export_keyword.setFocus()
        self.export_keyword.selectAll()

    def _save_current_as_log_preset(self):
        zh = self.language == 'zh'
        selected = self._selected_export_keys()
        if not selected:
            show_warning(self, '排障预设' if zh else 'Log Preset', '请先在左侧勾选要纳入预设的服务器与服务日志路径。' if zh else 'Check at least one service path first.')
            return
        dlg = QInputDialog(self)
        dlg.setWindowTitle('保存排障速查预设' if zh else 'Save Log Preset')
        dlg.setLabelText('预设名称（例如：车险核心投保集群 / 支付网关排障）' if zh else 'Preset name:')
        dlg.setOkButtonText('保存' if zh else 'Save')
        dlg.setCancelButtonText('取消' if zh else 'Cancel')
        if not dlg.exec():
            return
        name = (dlg.textValue() or '').strip()
        if not name:
            return
        ctx = int(self.export_context.value()) if hasattr(self, 'export_context') else 20
        try:
            presets = upsert_log_preset(name, selected, context_lines=ctx)
        except OpsSshError as exc:
            show_warning(self, '排障预设' if zh else 'Log Preset', str(exc))
            return
        saved_id = next((str(p.get('id') or '') for p in presets if p.get('name') == name), '')
        self._reload_log_presets_combo(presets, select_id=saved_id)
        show_success(self, '排障预设' if zh else 'Log Preset', f'已保存预设「{name}」（共 {len(selected)} 路日志），下次选择后粘贴单号回车即可并发截取。')

    def _delete_selected_log_preset(self):
        if not hasattr(self, 'preset_combo'):
            return
        preset = self.preset_combo.currentData()
        if not isinstance(preset, dict):
            return
        presets = delete_log_preset(str(preset.get('id') or ''))
        self._reload_log_presets_combo(presets)

    def _highlight_preview_terms(self):
        from PyQt6.QtGui import QColor, QTextCharFormat, QTextCursor, QTextDocument
        from PyQt6.QtWidgets import QTextEdit
        from ui.theme_manager import ThemeManager
        palette = ThemeManager.instance().palette()
        fmt = QTextCharFormat()
        fmt.setBackground(QColor(palette.get('SEARCH_MATCH', '#FFF0A6')))
        fmt.setForeground(QColor(palette.get('TEXT_STRONG', '#262438')))
        selections = []
        doc = self.result_preview.document()
        for term in self._capture_terms:
            if not term:
                continue
            cursor = QTextCursor(doc)
            while len(selections) < 300:
                cursor = doc.find(term, cursor, QTextDocument.FindFlag(0))
                if cursor.isNull():
                    break
                sel = QTextEdit.ExtraSelection()
                sel.cursor = cursor
                sel.format = fmt
                selections.append(sel)
        self.result_preview.setExtraSelections(selections)
        if selections:
            self.result_preview.setTextCursor(QTextCursor(selections[0].cursor))
            self.result_preview.centerCursor()

    def _copy_preview(self):
        from PyQt6.QtWidgets import QApplication
        text = self.result_preview.textCursor().selectedText() or self.result_preview.toPlainText()
        if text:
            QApplication.clipboard().setText(text.replace('\u2029', '\n'))

    def _selected_export_servers(self) -> list[dict]:
        keys = self._selected_export_keys()
        sids = {k.split('::', 1)[0] for k in keys if '::' in k}
        return [s for s in self._servers if s.get('id') in sids]

    def _browse_export_dir(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('ops_log_export_dir', self.export_dir_edit.text().strip() or os.path.expanduser('~'))
        path = get_existing_directory(
            self,
            '选择导出目录' if self.language == 'zh' else 'Export folder',
            start,
            language=self.language,
        )
        if path:
            remember_dialog_path('ops_log_export_dir', path, is_directory=True)
            self.export_dir_edit.setText(path)

    def _open_export_dir(self):
        path = self.export_dir_edit.text().strip()
        # 优先打开最近一次成功导出所在的关键字子目录
        if hasattr(self, 'result_table'):
            for row in range(self.result_table.rowCount() - 1, -1, -1):
                item = self.result_table.item(row, 4) or self.result_table.item(row, 3)
                if not item:
                    continue
                lp = item.data(Qt.ItemDataRole.UserRole) or item.text()
                if lp and os.path.isfile(str(lp)):
                    path = os.path.dirname(str(lp))
                    break
                if lp and os.path.isdir(str(lp)):
                    path = str(lp)
                    break
        if not path or not os.path.isdir(path):
            show_warning(self, 'PengTools', '导出目录无效' if self.language == 'zh' else 'Invalid folder')
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception:
            subprocess.Popen(['explorer', path], shell=False)


    def _export_current_session(self):
        """会话模式：弹框选导出文件夹，再导出当前主机 + 日志文件 + 关键字；运行中再次点击可取消。"""
        zh = self.language == 'zh'
        if self._running:
            self._cancel_export()
            return
        if not paramiko_available():
            show_error(self, 'PengTools', '未安装 paramiko' if zh else 'paramiko missing')
            return
        server = self._current_server()
        if not server:
            show_warning(self, 'PengTools', '请先选择服务器' if zh else 'Select a server')
            return
        if not server_has_credentials(server):
            show_warning(self, 'PengTools', '请先编辑服务器并保存密码' if zh else 'Save password first')
            return
        path = self._effective_log_path()
        if not path:
            show_warning(
                self, 'PengTools',
                '请填写日志目录并在「日志文件」中选择具体 .log' if zh else 'Select a log file',
            )
            return
        raw_kw = self.keyword_edit.text().strip()
        keyword, extras = parse_keywords(raw_kw)
        if not keyword:
            show_warning(self, 'PengTools', '请填写关键字（多个用逗号分隔）' if zh else 'Keyword required')
            return
        # 每次会话导出都弹框选目录（默认上次目录），禁用原生 COM 弹窗防 Windows+WebEngine 确认卡死
        start_dir = ''
        if hasattr(self, 'export_dir_edit'):
            start_dir = self.export_dir_edit.text().strip()
        if not start_dir:
            start_dir = str(load_log_settings().get('export_dir') or '').strip()
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start_dir = get_dialog_start_dir('ops_log_export_dir', start_dir)
        path_pick = get_existing_directory(
            self,
            '选择导出文件夹' if zh else 'Choose export folder',
            start_dir,
            language=self.language,
        )
        if not path_pick:
            return
        remember_dialog_path('ops_log_export_dir', path_pick, is_directory=True)
        export_dir = path_pick
        if hasattr(self, 'export_dir_edit'):
            self.export_dir_edit.setText(export_dir)
        svc_name = ''
        if hasattr(self, 'service_combo') and self.service_combo.currentText():
            svc_name = self.service_combo.currentText().strip()
        cap = self._capture_settings()
        if hasattr(self, 'context_spin'):
            try:
                cap['context_lines'] = int(self.context_spin.value())
            except Exception:
                pass
        context = int(cap.get('context_lines') or 20)
        timeout = int(cap.get('timeout_sec') or 60)
        case_i = bool(cap.get('case_insensitive', True))
        server_id = str(server.get('id') or '')
        file_size = self._lookup_log_file_size(server_id, path)
        self._persist_settings_from_ui()
        self._stop_term_grep_wait(clear_ui=False)
        self._export_gen += 1
        gen = self._export_gen
        cancel_event = threading.Event()
        self._export_cancel_event = cancel_event
        self._export_cancel_requested = False
        self._running = True
        self._export_source_mode = 'session'
        self._pending_preview_row = None
        self._capture_terms = [keyword] + [k for k in extras if k]
        self._result_rows = {}
        self._preview_has_hits = False
        if hasattr(self, 'result_table'):
            self.result_table.setRowCount(0)
        if hasattr(self, 'send_to_ai_btn'):
            self.send_to_ai_btn.setEnabled(False)
        self._sync_export_buttons()
        size_note = f'（{self._format_progress_bytes(file_size)}）' if file_size > 0 else ''
        busy_msg = (
            f'正在截取日志{size_note}…（再次点击「取消导出」可中断）'
            if zh else
            f'Extracting log{size_note}… (click again to cancel)'
        )
        self.status_label.setText(busy_msg)
        self.session_status.setText(busy_msg)
        self._session_hint(busy_msg)
        self._start_export_loading(
            total_jobs=1,
            total_hosts=1,
            workers_used=1,
            single_name=os.path.basename(path) or path,
            remote_size=file_size,
            source_mode='session',
        )
        self._console_append(f'[导出] 开始流式截取 {path}{size_note} -> {export_dir}')
        bridge = self._bridge
        job = {
            'server': dict(server),
            'server_id': server.get('id'),
            'service_id': 'session',
            'service_name': svc_name or 'session',
            'log_path': path,
            'file_size': file_size,
            'job_key': make_job_key(server_id, 'session'),
        }

        def job_run():
            try:
                results = extract_logs_parallel(
                    jobs=[job],
                    keyword=keyword,
                    extra_keywords=extras,
                    context_lines=context,
                    case_insensitive=case_i,
                    export_dir=export_dir,
                    timeout_sec=timeout,
                    max_workers=1,
                    on_result=lambda r: bridge.result_ready.emit(gen, r),
                    on_progress=lambda p: bridge.progress_updated.emit(gen, p),
                    cancel_event=cancel_event,
                )
                bridge.finished.emit(gen, results)
            except Exception as exc:
                bridge.failed.emit(gen, str(exc) or exc.__class__.__name__)

        try:
            threading.Thread(
                target=job_run,
                name=f'ops-log-export-{gen}',
                daemon=True,
            ).start()
        except Exception as exc:
            self._running = False
            self._export_cancel_event = None
            self._export_cancel_requested = False
            self._finish_export_loading(ok=False, label='导出启动失败' if zh else 'Export failed')
            self._sync_export_buttons()
            show_error(self, 'PengTools', str(exc) or exc.__class__.__name__)

    def _start_export(self):
        zh = self.language == 'zh'
        if self._running:
            self._cancel_export()
            return
        if not paramiko_available():
            show_error(self, 'PengTools', '未安装 paramiko' if zh else 'paramiko missing')
            return
        selected_keys = self._selected_export_keys()
        servers = list(self._servers)
        if not selected_keys:
            show_warning(self, 'PengTools', '请至少勾选一个服务日志路径' if zh else 'Select service log paths')
            return
        # 收集导出树中各服务项的指定文件覆盖（右键选择的日志文件）
        overrides: dict[str, str] = {}
        tree = self.export_server_list

        def _collect_overrides(node):
            for i in range(node.childCount()):
                ch = node.child(i)
                d = ch.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(d, dict) and d.get('type') == 'service':
                    ov = str(d.get('override_log_path') or '').strip()
                    jk = str(d.get('job_key') or '')
                    if ov and jk:
                        overrides[jk] = ov
                _collect_overrides(ch)

        _collect_overrides(tree.invisibleRootItem())
        jobs = build_export_jobs(
            servers,
            selected_keys=selected_keys if selected_keys else None,
            override_path='',
            override_paths=overrides or None,
        )
        if not jobs:
            show_warning(self, 'PengTools', '没有可导出的路径（请检查服务配置）' if zh else 'No export jobs')
            return
        raw_kw = self.export_keyword.text().strip() or self.keyword_edit.text().strip()
        keyword, extras = parse_keywords(raw_kw)
        if not keyword:
            show_warning(self, 'PengTools', '请填写关键字（多个用逗号分隔）' if zh else 'Keyword required')
            return
        export_dir = self.export_dir_edit.text().strip()
        if not export_dir:
            show_warning(self, 'PengTools', '请选择导出目录' if zh else 'Export folder required')
            return
        for job in jobs:
            s = job.get('server') or {}
            if not server_has_credentials(s):
                show_warning(self, 'PengTools', f'「{s.get("name")}」密码无效，请先编辑保存密码')
                return
        self._persist_settings_from_ui()
        self._export_gen += 1
        gen = self._export_gen
        cancel_event = threading.Event()
        self._export_cancel_event = cancel_event
        self._export_cancel_requested = False
        self._running = True
        self._export_source_mode = 'export'
        self._pending_preview_row = None
        self._sync_export_buttons()
        self._capture_terms = [keyword] + [k for k in extras if k]
        self.result_table.setRowCount(0)
        if hasattr(self, 'send_to_ai_btn'):
            self.send_to_ai_btn.setEnabled(False)
        self.result_preview.clear()
        self.preview_title.setText('')
        self._preview_has_hits = False
        cap = self._capture_settings()
        if hasattr(self, 'export_context'):
            try:
                cap['context_lines'] = int(self.export_context.value())
            except Exception:
                pass
        context = int(cap.get('context_lines') or 20)
        workers = int(cap.get('max_workers') or 4)
        timeout = int(cap.get('timeout_sec') or 60)
        case_i = bool(cap.get('case_insensitive', True))
        # 先为每个目标放一行初始状态，结果回来原地更新，进度一目了然
        self._result_rows = {}
        seen_hosts: set[tuple] = set()
        for job in jobs:
            server = job.get('server') or {}
            sid = str(server.get('id') or '')
            jp = str(job.get('log_path') or '').strip()
            known_sz = self._lookup_log_file_size(sid, jp)
            if known_sz > 0:
                job['file_size'] = known_sz
            hk = (sid, str(server.get('host') or ''), int(server.get('port') or 22))
            is_first_on_host = hk not in seen_hosts
            seen_hosts.add(hk)
            init_status = (
                ('截取中…' if zh else 'Running…')
                if (is_first_on_host and len(seen_hosts) <= workers)
                else ('排队中…' if zh else 'Queued…')
            )
            row = self.result_table.rowCount()
            self.result_table.insertRow(row)
            for col, cell in enumerate((
                str(server.get('name') or server.get('host') or ''),
                str(job.get('service_name') or ''),
                init_status,
                '-', str(job.get('log_path') or ''), '',
            )):
                self.result_table.setItem(row, col, QTableWidgetItem(cell))
            self._result_rows[str(job.get('job_key') or row)] = row
        # 导出时展示结果区
        if hasattr(self, 'result_panel'):
            self.result_panel.show()
        host_count = max(1, len(seen_hosts))
        eff_workers = min(max(1, workers), host_count)
        self.status_label.setText(
            f'正在并行截取 {len(jobs)} 条路径（{host_count} 台主机）…'
            if zh else
            f'Capturing {len(jobs)} paths ({host_count} hosts)…'
        )
        self._start_export_loading(
            total_jobs=len(jobs),
            total_hosts=host_count,
            workers_used=eff_workers,
            single_name=os.path.basename(str(jobs[0].get('log_path') or '')) if len(jobs) == 1 else '',
            remote_size=int(jobs[0].get('file_size') or 0) if len(jobs) == 1 else 0,
            source_mode='export',
        )
        bridge = self._bridge

        def job_run():
            try:
                results = extract_logs_parallel(
                    jobs=jobs,
                    keyword=keyword,
                    extra_keywords=extras,
                    context_lines=context,
                    case_insensitive=case_i,
                    export_dir=export_dir,
                    timeout_sec=timeout,
                    max_workers=workers,
                    on_result=lambda r: bridge.result_ready.emit(gen, r),
                    on_progress=lambda p: bridge.progress_updated.emit(gen, p),
                    cancel_event=cancel_event,
                )
                bridge.finished.emit(gen, results)
            except Exception as exc:
                bridge.failed.emit(gen, str(exc) or exc.__class__.__name__)

        try:
            threading.Thread(
                target=job_run,
                name=f'ops-log-export-{gen}',
                daemon=True,
            ).start()
        except Exception as exc:
            self._running = False
            self._export_cancel_event = None
            self._export_cancel_requested = False
            self._finish_export_loading(ok=False, label='导出启动失败' if zh else 'Export failed')
            self._sync_export_buttons()
            show_error(self, 'PengTools', str(exc) or exc.__class__.__name__)
            return
        self._set_work_mode('export')

    def _on_result_row(self, gen: int, result: dict):
        if gen != self._export_gen:
            return
        key = str(result.get('job_key') or '')
        if key:
            self._export_done_keys.add(key)
        self._export_done_jobs += 1
        row = getattr(self, '_result_rows', {}).get(key, -1)
        if row < 0 or row >= self.result_table.rowCount():
            row = self.result_table.rowCount()
            self.result_table.insertRow(row)
        name = str(result.get('server_name') or result.get('host') or '')
        ok = bool(result.get('ok'))
        cancelled = bool(result.get('cancelled'))
        hits = int(result.get('line_count') or 0) if ok else 0
        if ok:
            self._export_ok_jobs += 1
            self._export_hits_total += hits
        elif not cancelled:
            self._export_fail_jobs += 1
        if cancelled:
            status = '已取消' if self.language == 'zh' else 'Cancelled'
        else:
            status = ('成功' if ok else '失败') if self.language == 'zh' else ('OK' if ok else 'Fail')
            if ok and hits == 0:
                status = '成功·0命中' if self.language == 'zh' else 'OK·0 hits'
            elif ok and result.get('truncated'):
                status = '成功·已截断' if self.language == 'zh' else 'OK·truncated'
            msg = str(result.get('message') or '')
            if not ok and msg:
                status = f'{status}: {msg[:40]}'
        msg = str(result.get('message') or '')
        svc = str(result.get('service_name') or '')
        time_str = datetime.now().strftime('%H:%M:%S')
        values = [
            name,
            svc,
            status,
            str(result.get('line_count') if ok else '-'),
            str(result.get('local_path') or msg),
            time_str,
        ]
        from PyQt6.QtGui import QColor
        for col, cell in enumerate(values):
            item = QTableWidgetItem(cell)
            if col == 2:
                item.setForeground(QColor('#64748B' if cancelled else ('#059669' if ok else '#DC2626')))
                if msg:
                    item.setToolTip(msg)
            if col == 4 and result.get('local_path'):
                item.setData(Qt.ItemDataRole.UserRole, result.get('local_path'))
            self.result_table.setItem(row, col, item)
        if ok and result.get('local_path') and hasattr(self, 'send_to_ai_btn'):
            self.send_to_ai_btn.setEnabled(True)
        # 自动预览：合并到下一事件循环周期执行，避免多台服务器同时完成时主线程连续排版卡顿
        if ok and result.get('local_path') and hasattr(self, 'capture_workspace') and self.capture_workspace.isVisible():
            if self.result_preview.document().isEmpty() or (hits and not getattr(self, '_preview_has_hits', False)):
                self._preview_has_hits = bool(hits)
                should_schedule = self._pending_preview_row is None
                self._pending_preview_row = row
                if should_schedule:
                    QTimer.singleShot(0, lambda g=gen: self._flush_pending_preview(g))
        # 同步到会话控制台摘要
        self._console_append(f"[截取] {name}/{svc}: {status}")
        self._refresh_batch_progress_ui()

    def _on_export_finished(self, gen: int, results: list):
        if gen != self._export_gen:
            return
        was_cancelled = bool(self._export_cancel_requested) or any(r.get('cancelled') for r in (results or []))
        self._running = False
        self._export_cancel_event = None
        self._export_cancel_requested = False
        self._refresh_export_selection()
        self._sync_export_buttons()
        ok_n = sum(1 for r in results if r.get('ok'))
        hits = sum(int(r.get('line_count') or 0) for r in results if r.get('ok'))
        zh = self.language == 'zh'
        if was_cancelled:
            self._finish_export_loading(
                cancelled=True,
                label='已取消日志截取' if zh else 'Log capture cancelled',
            )
        elif ok_n > 0:
            fin_label = (
                (f'截取完成 · 共 {hits:,} 行' if hits else '截取完成 · 无命中')
                if zh else
                (f'Done · {hits:,} lines' if hits else 'Done · 0 hits')
            )
            self._finish_export_loading(ok=True, label=fin_label)
        else:
            first_err_short = next((str(r.get('message') or '') for r in (results or []) if not r.get('ok') and r.get('message')), '')
            self._finish_export_loading(
                ok=False,
                label=(first_err_short[:32] if first_err_short else ('日志截取失败' if zh else 'Log capture failed')),
            )
        done_msg = (
            (f'已取消（已完成 {ok_n}/{len(results)}）' if was_cancelled else f'完成：{ok_n}/{len(results)} 成功')
            if zh else
            (f'Cancelled ({ok_n}/{len(results)} done)' if was_cancelled else f'Done: {ok_n}/{len(results)}')
        )
        self.status_label.setText(done_msg)
        self._update_session_status_label()
        paths = [str(r.get('local_path') or '') for r in (results or []) if r.get('ok') and r.get('local_path')]
        if paths:
            parent = os.path.dirname(paths[0])
            prefix = ('已取消 · 已保存' if zh else 'Cancelled · saved') if was_cancelled else ('完成' if zh else 'Done')
            summary = (
                f'{prefix} {ok_n}/{len(results)} · 共 {hits} 行 · {parent}'
                if zh else
                f'{prefix} {ok_n}/{len(results)} · {hits} lines · {parent}'
            )
            self.status_label.setText(summary)
            self._session_hint(summary)
            if not was_cancelled:
                QTimer.singleShot(0, lambda p=list(paths): self._offer_open_export(p))
        elif was_cancelled:
            cancel_msg = '已取消导出' if zh else 'Export cancelled'
            self.status_label.setText(cancel_msg)
            self._session_hint(cancel_msg)
        elif results:
            first_err = next((str(r.get('message') or '') for r in results if not r.get('ok') and r.get('message')), '')
            if first_err:
                self._session_hint(first_err)
                show_warning(self, 'PengTools', first_err)

    def _append_quick_keyword(self, term: str) -> None:
        """向多机截取关键字栏智能追加常用异常关键字（自动去重）。"""
        kw = str(term or '').strip()
        if not kw:
            return
        cur = self.export_keyword.text().strip()
        existing = [x.strip() for x in cur.replace('，', ',').split(',') if x.strip()]
        if any(x.lower() == kw.lower() for x in existing):
            return
        existing.append(kw)
        self.export_keyword.setText(', '.join(existing))

    def _collect_exported_paths(self) -> list[str]:
        paths: list[str] = []
        for row in range(self.result_table.rowCount()):
            item = self.result_table.item(row, 4)
            if item is None:
                continue
            p = str(item.data(Qt.ItemDataRole.UserRole) or '').strip()
            if p and os.path.isfile(p) and p not in paths:
                paths.append(p)
        return paths

    def _send_exports_to_ai(self, paths: list[str] | None = None) -> bool:
        """将多机导出的本地日志文件一键载入 AI 日志与系统排查并开始聚合扫描。"""
        targets = [p for p in (paths if paths is not None else self._collect_exported_paths()) if p and os.path.isfile(p)]
        if not targets:
            show_warning(
                self,
                'PengTools',
                '当前没有可分析的导出日志文件，请先完成截取导出。' if self.language == 'zh' else 'No exported log files to analyze.',
            )
            return False
        self.log_workspaces.setCurrentIndex(1)
        if getattr(self, 'log_analysis_workspace', None) is None:
            self._open_log_analysis(1)
        ws = getattr(self, 'log_analysis_workspace', None)
        if ws is None or not hasattr(ws, 'load_local_files_for_analysis'):
            return False
        return bool(ws.load_local_files_for_analysis(targets, auto_start=True))

    def _offer_open_export(self, paths: list[str]):
        """导出成功后询问打开文件或所在文件夹。"""
        existing = [p for p in paths if p and os.path.exists(p)]
        if not existing:
            return
        zh = self.language == 'zh'
        first = existing[0]
        folder = first if os.path.isdir(first) else os.path.dirname(first)
        actions = []
        if os.path.isfile(first) and len(existing) == 1:
            actions.append(('open_file', '打开文件' if zh else 'Open file', True))
            actions.append(('open_folder', '打开文件夹' if zh else 'Open folder', False))
        else:
            actions.append(('open_folder', '打开文件夹' if zh else 'Open folder', True))
        choice = offer_next_steps(
            self,
            '导出完成' if zh else 'Export done',
            (f'已导出 {len(existing)} 个文件。\n{first}' if zh else f'Exported {len(existing)} file(s).\n{first}'),
            actions,
            recommended=actions[0][0],
        )
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        if choice == 'open_file':
            QDesktopServices.openUrl(QUrl.fromLocalFile(first))
        elif choice == 'open_folder' and folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _on_export_failed(self, gen: int, message: str):
        if gen != self._export_gen:
            return
        self._running = False
        self._export_cancel_event = None
        self._export_cancel_requested = False
        self._finish_export_loading(ok=False, label=str(message or '')[:32])
        self._refresh_export_selection()
        self._sync_export_buttons()
        self.status_label.setText(message)
        self._session_hint(message)
        show_error(self, 'PengTools', message)

    def _open_selected_result(self, *_args):
        row = self.result_table.currentRow()
        if row < 0:
            return
        item = self.result_table.item(row, 4) or self.result_table.item(row, 3)
        if not item:
            return
        path = item.data(Qt.ItemDataRole.UserRole) or item.text()
        if path and os.path.isfile(path):
            try:
                os.startfile(path)  # type: ignore[attr-defined]
            except Exception:
                pass

    def _on_theme_changed_for_terms(self, _theme_id=None):
        for sess in list(getattr(self, '_term_sessions', []) or []):
            w = sess.get('widget')
            if w is not None and hasattr(w, 'refresh_theme'):
                try:
                    w.refresh_theme()
                except Exception:
                    pass

    def agent_shutdown_cleanup(self) -> bool:
        analysis = getattr(self, 'log_analysis_workspace', None)
        return analysis is None or analysis.shutdown()

    def closeEvent(self, event):
        if not self.agent_shutdown_cleanup():
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        self._closing = True
        self._cancel_list_ssh_test()
        self._stop_term_grep_wait(clear_ui=True)
        self._cancel_remote_download(silent=True)
        self._export_gen += 1
        self._download_gen += 1
        if hasattr(self, '_export_tick_timer'):
            self._export_tick_timer.stop()
        for overlay in (getattr(self, '_ops_loading', None), getattr(self, '_list_ssh_loading', None)):
            if overlay is not None:
                try:
                    overlay.hide_now()
                except Exception:
                    pass
        ev = getattr(self, '_export_cancel_event', None)
        if ev is not None:
            ev.set()
        pick_worker = getattr(self, '_pick_log_worker', None)
        if pick_worker is not None:
            for sig in (pick_worker.ok, pick_worker.fail):
                try:
                    sig.disconnect()
                except (TypeError, RuntimeError):
                    pass
        self._finish_query_wait()
        set_button_busy(self.nl_query_btn, False)
        try:
            from ui.theme_manager import ThemeManager
            ThemeManager.instance().remove_listener(self._on_theme_changed_for_terms)
        except Exception:
            pass
        for sess in list(getattr(self, '_term_sessions', []) or []):
            try:
                self._close_session_resources(sess)
            except Exception:
                pass
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        super().closeEvent(event)

    # ── 读取/截取 Loading 与实时进度反馈 ──────────────────
    def _ensure_ops_loading(self):
        if self._ops_loading is None:
            from ui.aurora_progress import AuroraProgress
            self._ops_loading = AuroraProgress(self)
        return self._ops_loading

    @staticmethod
    def _format_progress_bytes(num_bytes: int) -> str:
        value = float(max(0, int(num_bytes or 0)))
        for unit in ('B', 'KB', 'MB', 'GB'):
            if value < 1024 or unit == 'GB':
                return f'{int(value)} {unit}' if unit == 'B' else f'{value:.1f} {unit}'
            value /= 1024
        return f'{int(num_bytes or 0)} B'

    def _start_bg_loading(self, label: str, *, immediate: bool = False) -> int | None:
        if not label or self._closing:
            return None
        loading = self._ensure_ops_loading()
        return loading.start_busy(label, immediate=immediate)

    def _finish_bg_loading(self, token: int | None, *, ok: bool = True, label: str = '') -> None:
        if token is None or self._ops_loading is None:
            return
        if ok:
            self._ops_loading.finish(label, token=token)
        else:
            self._ops_loading.fail(label or ('操作失败' if self.language == 'zh' else 'Failed'), token=token)

    def _start_export_loading(
        self,
        *,
        total_jobs: int,
        total_hosts: int = 1,
        workers_used: int = 1,
        single_name: str = '',
        remote_size: int = 0,
        source_mode: str = 'export',
    ) -> None:
        zh = self.language == 'zh'
        self._export_started_at = time.monotonic()
        self._export_total_jobs = max(1, int(total_jobs or 1))
        self._export_total_hosts = max(1, int(total_hosts or 1))
        self._export_workers_used = max(1, int(workers_used or 1))
        self._export_done_jobs = 0
        self._export_ok_jobs = 0
        self._export_fail_jobs = 0
        self._export_hits_total = 0
        self._export_done_keys = set()
        self._export_single_target_name = str(single_name or '')
        self._export_single_remote_size = max(0, int(remote_size or 0))
        self._export_latest_progress = None
        self._export_source_mode = source_mode
        if self._export_total_jobs == 1:
            size_part = (
                f'（{self._format_progress_bytes(self._export_single_remote_size)}）'
                if self._export_single_remote_size > 0 else ''
            )
            label = (
                f'正在截取日志：{self._export_single_target_name}{size_part}…'
                if zh and self._export_single_target_name else
                (f'正在截取日志{size_part}…' if zh else f'Extracting log{size_part}…')
            )
        else:
            label = (
                f'正在并行截取 {self._export_total_jobs} 个目标（{self._export_total_hosts} 台主机）…'
                if zh else
                f'Capturing {self._export_total_jobs} targets ({self._export_total_hosts} hosts)…'
            )
        if source_mode == 'session' and hasattr(self, 'session_capture_box'):
            self._session_capture_mode = 'export'
            self.session_capture_label.setText(label)
            self.session_capture_bar.setRange(0, 0)
            self.session_capture_action_btn.setText('取消' if zh else 'Cancel')
            self.session_capture_action_btn.setEnabled(True)
            self.session_capture_action_btn.show()
            self.session_capture_box.show()
        if source_mode == 'export' and hasattr(self, 'batch_progress_box'):
            self.batch_progress_bar.setRange(0, 0)
            self.batch_pct_label.setText('等待中…' if zh else 'Waiting…')
            self.batch_cancel_btn.setText('取消截取' if zh else 'Cancel')
            self.batch_cancel_btn.setEnabled(True)
            self.batch_cancel_btn.show()
            self.batch_progress_box.show()
            self._refresh_batch_progress_ui()
        # 截取/导出已在对应工作区展示内联进度条与取消按钮，不再重复弹右上角浮层
        self._export_loading_token = None
        self._export_tick_timer.start()

    def _update_export_loading_label(self, label: str) -> None:
        if self._ops_loading is None or self._export_loading_token is None:
            return
        self._ops_loading.update_label(label, token=self._export_loading_token)

    def _finish_export_loading(
        self,
        *,
        ok: bool = True,
        cancelled: bool = False,
        label: str = '',
    ) -> None:
        if hasattr(self, '_export_tick_timer'):
            self._export_tick_timer.stop()
        zh = self.language == 'zh'
        sec = int(max(0, round(time.monotonic() - self._export_started_at))) if self._export_started_at > 0 else 0
        fin_gen = self._export_gen
        if self._session_capture_mode == 'export' and hasattr(self, 'session_capture_box'):
            self._session_capture_mode = ''
            self.session_capture_bar.setRange(0, 100)
            self.session_capture_bar.setValue(100 if (ok and not cancelled) else 0)
            self.session_capture_action_btn.hide()
            summary = label or (
                ('已取消截取' if cancelled else ('截取完成' if ok else '截取失败'))
                if zh else
                ('Cancelled' if cancelled else ('Done' if ok else 'Failed'))
            )
            if sec > 0:
                summary = f'{summary} · {sec}s'
            self.session_capture_label.setText(summary)
            QTimer.singleShot(3500, lambda g=fin_gen: self._maybe_hide_session_capture_box(g))
        if self._export_source_mode == 'export' and hasattr(self, 'batch_progress_box') and self.batch_progress_box.isVisible():
            self.batch_cancel_btn.hide()
            self.batch_progress_bar.setRange(0, 100)
            if cancelled:
                pct = int(min(self._export_done_jobs, self._export_total_jobs) * 100 / max(1, self._export_total_jobs))
                self.batch_progress_bar.setValue(pct)
                self.batch_pct_label.setText(f'{pct}%')
                self.batch_progress_label.setText(
                    f'已取消截取 · 已完成 {self._export_done_jobs}/{self._export_total_jobs} · 耗时 {sec}s'
                    if zh else
                    f'Cancelled · {self._export_done_jobs}/{self._export_total_jobs} done · {sec}s'
                )
            elif ok:
                self.batch_progress_bar.setValue(100)
                self.batch_pct_label.setText('100%')
                fail_part = f' · 失败 {self._export_fail_jobs}' if self._export_fail_jobs else ''
                self.batch_progress_label.setText(
                    f'截取完成 · 成功 {self._export_ok_jobs}/{self._export_total_jobs}{fail_part} · 共 {self._export_hits_total:,} 行 · 耗时 {sec}s'
                    if zh else
                    f'Done · {self._export_ok_jobs}/{self._export_total_jobs} ok · {self._export_hits_total:,} lines · {sec}s'
                )
            else:
                self.batch_progress_bar.setValue(0)
                self.batch_pct_label.setText('失败' if zh else 'Failed')
                self.batch_progress_label.setText(
                    f'{label or ("截取失败" if zh else "Capture failed")} · 耗时 {sec}s'
                )
        token = self._export_loading_token
        self._export_loading_token = None
        self._export_latest_progress = None
        if token is None or self._ops_loading is None:
            return
        if cancelled:
            self._ops_loading.cancel(label, token=token)
        elif ok:
            self._ops_loading.finish(label, token=token)
        else:
            self._ops_loading.fail(label, token=token)

    def _format_export_progress_text(self, info: dict | None, elapsed_sec: int) -> str:
        zh = self.language == 'zh'
        phase = str((info or {}).get('phase') or 'connecting')
        remote_size = int((info or {}).get('remote_size') or self._export_single_remote_size or 0)
        recv_bytes = int((info or {}).get('bytes') or 0)
        lines = int((info or {}).get('line_count') or 0)
        size_part = f'（{self._format_progress_bytes(remote_size)}）' if remote_size > 0 else ''
        if phase == 'connecting':
            return (
                f'正在连接服务器… · {elapsed_sec}s'
                if zh else
                f'Connecting SSH… · {elapsed_sec}s'
            )
        if phase == 'resolving':
            return (
                f'正在定位日志文件… · {elapsed_sec}s'
                if zh else
                f'Locating log file… · {elapsed_sec}s'
            )
        if phase == 'receiving' and recv_bytes > 0:
            bytes_txt = self._format_progress_bytes(recv_bytes)
            if lines > 0:
                return (
                    f'正在读取日志 · {lines:,} 行 · {bytes_txt}'
                    if zh else
                    f'Reading log · {lines:,} lines · {bytes_txt}'
                )
            return (
                f'正在读取日志 · {bytes_txt} · {elapsed_sec}s'
                if zh else
                f'Reading log · {bytes_txt} · {elapsed_sec}s'
            )
        return (
            f'正在检索日志{size_part} · {elapsed_sec}s'
            if zh else
            f'Scanning log{size_part} · {elapsed_sec}s'
        )

    def _on_export_progress(self, gen: int, info: dict) -> None:
        if gen != self._export_gen or not self._running or self._closing:
            return
        zh = self.language == 'zh'
        sec = int(max(0, round(float(info.get('elapsed_sec') or (time.monotonic() - self._export_started_at)))))
        remote_size = int(info.get('remote_size') or 0)
        if self._export_total_jobs == 1:
            if remote_size > 0:
                self._export_single_remote_size = remote_size
            self._export_latest_progress = dict(info)
            if not self._export_cancel_requested:
                label = self._format_export_progress_text(info, sec)
                self._update_export_loading_label(label)
                hint = (
                    f'{label}（再次点击「取消导出」可中断）'
                    if zh else
                    f'{label} (click Cancel to stop)'
                )
                self.status_label.setText(label)
                self.session_status.setText(label)
                self._session_hint(hint)
                if self._session_capture_mode == 'export' and hasattr(self, 'session_capture_label'):
                    self.session_capture_label.setText(label)
                if self._export_source_mode == 'export' and hasattr(self, 'batch_progress_box') and self.batch_progress_box.isVisible():
                    self.batch_progress_label.setText(label)

        key = str(info.get('job_key') or '')
        if key and key not in self._export_done_keys:
            row = getattr(self, '_result_rows', {}).get(key, -1)
            if 0 <= row < self.result_table.rowCount():
                phase = str(info.get('phase') or 'scanning')
                recv_bytes = int(info.get('bytes') or 0)
                lines = int(info.get('line_count') or 0)
                size_part = f'（{self._format_progress_bytes(remote_size)}）' if remote_size > 0 else ''
                if phase == 'connecting':
                    cell = '连接中…' if zh else 'Connecting…'
                elif phase == 'resolving':
                    cell = '定位日志…' if zh else 'Locating…'
                elif phase == 'receiving' and recv_bytes > 0:
                    btxt = self._format_progress_bytes(recv_bytes)
                    cell = (
                        f'读取中 · {lines:,} 行 ({btxt})'
                        if zh else
                        f'Reading · {lines:,} lines ({btxt})'
                    )
                else:
                    cell = (
                        f'检索中{size_part} · {sec}s'
                        if zh else
                        f'Scanning{size_part} · {sec}s'
                    )
                item = self.result_table.item(row, 2)
                if item is not None:
                    item.setText(cell)

    def _on_export_elapsed_tick(self) -> None:
        if not self._running or self._closing or self._export_cancel_requested:
            return
        sec = int(max(0, time.monotonic() - self._export_started_at))
        if sec <= 0:
            return
        zh = self.language == 'zh'
        if self._export_total_jobs == 1:
            label = self._format_export_progress_text(self._export_latest_progress, sec)
            self.status_label.setText(label)
            self.session_status.setText(label)
            if self._session_capture_mode == 'export' and hasattr(self, 'session_capture_label'):
                self.session_capture_label.setText(label)
            if self._export_source_mode == 'export' and hasattr(self, 'batch_progress_box') and self.batch_progress_box.isVisible():
                self.batch_progress_label.setText(label)
        else:
            self._refresh_batch_progress_ui()

    def _on_download_progress(self, dl_gen: int, transferred: int, total: int) -> None:
        if dl_gen != self._download_gen or not self._downloading or self._closing:
            return
        zh = self.language == 'zh'
        done_b = max(0, int(transferred or 0))
        total_b = max(0, int(total or 0))
        now = time.monotonic()
        last_t, last_b = self._download_last_sample
        dt = now - last_t
        if dt >= 0.45 and done_b >= last_b:
            inst = (done_b - last_b) / dt
            if self._download_speed_bps <= 0:
                self._download_speed_bps = inst
            else:
                self._download_speed_bps = self._download_speed_bps * 0.6 + inst * 0.4
            self._download_last_sample = (now, done_b)
        elapsed = max(0.1, now - self._download_started_at)
        speed_bps = self._download_speed_bps if self._download_speed_bps > 0 else (done_b / elapsed)
        speed_txt = f'{self._format_progress_bytes(int(speed_bps))}/s' if speed_bps > 0 else ''
        done_txt = self._format_progress_bytes(done_b)

        if total_b > 0:
            pct = max(0, min(100, int(done_b * 100 / total_b)))
            total_txt = self._format_progress_bytes(total_b)
            eta_part = ''
            if speed_bps > 1 and done_b < total_b:
                rem_sec = int((total_b - done_b) / speed_bps)
                eta_part = (
                    f' · 剩余约 {self._format_duration_short(rem_sec)}'
                    if zh else
                    f' · ETA {self._format_duration_short(rem_sec)}'
                )
            speed_part = f' · {speed_txt}' if speed_txt else ''
            meta = f'{done_txt} / {total_txt}{speed_part}{eta_part}'
            if hasattr(self, 'download_progress_box'):
                if self.download_progress_bar.maximum() != 100:
                    self.download_progress_bar.setRange(0, 100)
                self.download_progress_bar.setValue(pct)
                self.download_pct_label.setText(f'{pct}%')
                self.download_meta_label.setText(meta)
        else:
            speed_part = f' · {speed_txt}' if speed_txt else ''
            meta = f'{done_txt}{speed_part}'
            if hasattr(self, 'download_progress_box'):
                if self.download_progress_bar.maximum() != 0:
                    self.download_progress_bar.setRange(0, 0)
                self.download_pct_label.setText('…')
                self.download_meta_label.setText(meta)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        for overlay in (getattr(self, '_ops_loading', None), getattr(self, '_list_ssh_loading', None)):
            if overlay is not None:
                try:
                    overlay.place_overlay(self)
                except Exception:
                    pass

    @staticmethod
    def _format_duration_short(seconds: int) -> str:
        s = max(0, int(seconds or 0))
        if s < 60:
            return f'{s}s'
        m, rem = divmod(s, 60)
        if m < 60:
            return f'{m}m{rem:02d}s'
        h, rem_m = divmod(m, 60)
        return f'{h}h{rem_m:02d}m'

    @staticmethod
    def _close_single_handle(handle: object) -> None:
        if handle is None:
            return
        try:
            if hasattr(handle, 'get_channel'):
                ch = handle.get_channel()
                if ch is not None and hasattr(ch, 'close'):
                    ch.close()
        except Exception:
            pass
        try:
            if hasattr(handle, 'close'):
                handle.close()
        except Exception:
            pass

    def _remember_log_file_size(self, server_id: str, path: str, size_bytes: int) -> None:
        p = str(path or '').strip()
        sz = max(0, int(size_bytes or 0))
        if not p or sz <= 0:
            return
        self._log_file_sizes[(str(server_id or ''), p)] = sz

    def _lookup_log_file_size(self, server_id: str, path: str) -> int:
        p = str(path or '').strip()
        if not p:
            return 0
        sid = str(server_id or '')
        if (sid, p) in self._log_file_sizes:
            return int(self._log_file_sizes[(sid, p)])
        if ('', p) in self._log_file_sizes:
            return int(self._log_file_sizes[('', p)])
        return 0

    def _flush_pending_preview(self, gen: int) -> None:
        row = self._pending_preview_row
        self._pending_preview_row = None
        if gen != self._export_gen or self._closing or row is None:
            return
        if 0 <= row < self.result_table.rowCount():
            self.result_table.setCurrentCell(row, 0)

    def _refresh_batch_progress_ui(self) -> None:
        if not hasattr(self, 'batch_progress_box') or not self.batch_progress_box.isVisible():
            return
        if not self._running or self._export_cancel_requested:
            return
        zh = self.language == 'zh'
        total = max(1, self._export_total_jobs)
        done = min(self._export_done_jobs, total)
        sec = int(max(0, time.monotonic() - self._export_started_at))
        if total == 1:
            if self._export_latest_progress is not None:
                self.batch_progress_label.setText(
                    self._format_export_progress_text(self._export_latest_progress, sec)
                )
            else:
                self.batch_progress_label.setText(
                    f'正在截取日志… · {sec}s' if zh else f'Capturing log… · {sec}s'
                )
            if self.batch_progress_bar.maximum() != 0:
                self.batch_progress_bar.setRange(0, 0)
            self.batch_pct_label.setText('等待中…' if zh else 'Waiting…')
            return
        in_progress = max(0, total - done)
        if done == 0:
            if self.batch_progress_bar.maximum() != 0:
                self.batch_progress_bar.setRange(0, 0)
            self.batch_pct_label.setText(f'0/{total}')
        else:
            if self.batch_progress_bar.maximum() != total:
                self.batch_progress_bar.setRange(0, total)
            self.batch_progress_bar.setValue(done)
            pct = max(1, min(99, int(done * 100 / total)))
            self.batch_pct_label.setText(f'{pct}% ({done}/{total})')
        fail_part = f' · 失败 {self._export_fail_jobs}' if self._export_fail_jobs else ''
        hits_part = f' · 命中 {self._export_hits_total:,} 行' if self._export_hits_total else ''
        self.batch_progress_label.setText(
            f'并行截取中 · 已完成 {done}/{total} · 剩余 {in_progress}（{self._export_total_hosts} 台主机）{fail_part}{hits_part} · {sec}s'
            if zh else
            f'Capturing · {done}/{total} done · {in_progress} left ({self._export_total_hosts} hosts){fail_part}{hits_part} · {sec}s'
        )

    def _maybe_hide_session_capture_box(self, gen: int) -> None:
        if self._closing or self._running or self._session_capture_mode:
            return
        if gen != self._export_gen:
            return
        if hasattr(self, 'session_capture_box'):
            self.session_capture_box.hide()

    def _on_session_capture_action(self) -> None:
        if self._session_capture_mode == 'export' and self._running:
            self._cancel_export()
            return
        if self._session_capture_mode == 'term_grep':
            term = self._term_grep_term
            if term is not None and hasattr(term, 'send_interrupt'):
                term.send_interrupt()
            self._stop_term_grep_wait(clear_ui=False)
            zh = self.language == 'zh'
            self.session_capture_bar.setRange(0, 100)
            self.session_capture_bar.setValue(0)
            self.session_capture_label.setText('已发送中断信号 (Ctrl+C)' if zh else 'Sent interrupt (Ctrl+C)')
            self.session_capture_action_btn.hide()
            gen = self._term_grep_gen
            QTimer.singleShot(2500, lambda g=gen: self._maybe_hide_term_grep_box(g))

    def _start_term_grep_wait(self, term, log_path: str, file_size: int = 0) -> None:
        self._stop_term_grep_wait(clear_ui=False)
        if self._running:
            return
        self._term_grep_gen += 1
        self._term_grep_term = term
        self._term_grep_started_at = time.monotonic()
        self._term_grep_size = max(0, int(file_size or 0))
        self._term_grep_saw_output = False
        self._term_grep_rx_count = 0
        try:
            self._term_grep_start_row = int(term.cursor_abs_row()) if hasattr(term, 'cursor_abs_row') else 0
            self._term_grep_prompt = str(term.cursor_line_text() or '').strip() if hasattr(term, 'cursor_line_text') else ''
        except Exception:
            self._term_grep_start_row = 0
            self._term_grep_prompt = ''
        term.response_received.connect(self._on_term_grep_response)
        term.connection_closed.connect(self._on_term_grep_closed)
        zh = self.language == 'zh'
        size_part = f'（{self._format_progress_bytes(self._term_grep_size)}）' if self._term_grep_size > 0 else ''
        self._session_capture_mode = 'term_grep'
        if hasattr(self, 'session_capture_box'):
            self.session_capture_label.setText(
                f'终端检索中{size_part} · 0s（输出见右侧终端）'
                if zh else
                f'Scanning in terminal{size_part} · 0s'
            )
            self.session_capture_bar.setRange(0, 0)
            self.session_capture_action_btn.setText('中断' if zh else 'Stop')
            self.session_capture_action_btn.setEnabled(True)
            self.session_capture_action_btn.show()
            self.session_capture_box.show()
        self._term_grep_tick_timer.start()

    def _stop_term_grep_wait(self, *, clear_ui: bool = True) -> None:
        self._term_grep_tick_timer.stop()
        self._term_grep_idle_timer.stop()
        term = self._term_grep_term
        self._term_grep_term = None
        if term is not None:
            for sig, slot in (
                (term.response_received, self._on_term_grep_response),
                (term.connection_closed, self._on_term_grep_closed),
            ):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        if self._session_capture_mode == 'term_grep':
            self._session_capture_mode = ''
            if clear_ui and hasattr(self, 'session_capture_box'):
                self.session_capture_box.hide()

    def _is_term_prompt_ready(self, term) -> bool:
        if term is None or not hasattr(term, 'cursor_line_text'):
            return False
        try:
            cur_row = int(term.cursor_abs_row()) if hasattr(term, 'cursor_abs_row') else 0
            cur_line = str(term.cursor_line_text() or '').strip()
        except Exception:
            return False
        if not cur_line:
            return False
        scrolled_or_echoed = (
            cur_row > self._term_grep_start_row
            or (self._term_grep_rx_count >= 2 and (time.monotonic() - self._term_grep_started_at) >= 0.25)
        )
        if not scrolled_or_echoed:
            return False
        if self._term_grep_prompt and cur_line == self._term_grep_prompt:
            return True
        if self._term_grep_saw_output and cur_line[-1] in ('$', '#', '>', '%', '❯') and len(cur_line) <= 120:
            return True
        return False

    def _on_term_grep_response(self) -> None:
        term = self._term_grep_term
        if term is None or self._session_capture_mode != 'term_grep':
            return
        self._term_grep_rx_count += 1
        now = time.monotonic()
        elapsed = now - self._term_grep_started_at
        if elapsed >= 0.45:
            self._term_grep_saw_output = True
        if self._is_term_prompt_ready(term):
            self._term_grep_idle_timer.start(200)
        elif self._term_grep_saw_output:
            self._term_grep_idle_timer.start(1600)

    def _on_term_grep_idle_check(self) -> None:
        term = self._term_grep_term
        if term is None or self._session_capture_mode != 'term_grep':
            return
        if not self._is_term_prompt_ready(term):
            return
        sec = int(max(0, round(time.monotonic() - self._term_grep_started_at)))
        zh = self.language == 'zh'
        self._stop_term_grep_wait(clear_ui=False)
        if hasattr(self, 'session_capture_box'):
            self.session_capture_bar.setRange(0, 100)
            self.session_capture_bar.setValue(100)
            self.session_capture_action_btn.hide()
            self.session_capture_label.setText(
                f'终端检索完成 · 耗时 {sec}s' if zh else f'Terminal grep done · {sec}s'
            )
            gen = self._term_grep_gen
            QTimer.singleShot(2500, lambda g=gen: self._maybe_hide_term_grep_box(g))

    def _on_term_grep_tick(self) -> None:
        if self._session_capture_mode != 'term_grep' or self._closing:
            self._term_grep_tick_timer.stop()
            return
        sec = int(max(0, time.monotonic() - self._term_grep_started_at))
        zh = self.language == 'zh'
        size_part = f'（{self._format_progress_bytes(self._term_grep_size)}）' if self._term_grep_size > 0 else ''
        if self._term_grep_saw_output:
            text = (
                f'终端输出检索结果中{size_part} · {sec}s'
                if zh else
                f'Streaming results in terminal{size_part} · {sec}s'
            )
        else:
            text = (
                f'终端检索中{size_part} · {sec}s（输出见右侧终端）'
                if zh else
                f'Scanning in terminal{size_part} · {sec}s'
            )
        if hasattr(self, 'session_capture_label'):
            self.session_capture_label.setText(text)
        # 兜底：若提示符已恢复但未触发新响应，检测一次并自动结束等待条
        if sec >= 1 and self._is_term_prompt_ready(self._term_grep_term):
            self._on_term_grep_idle_check()

    def _on_term_grep_closed(self) -> None:
        self._stop_term_grep_wait(clear_ui=True)

    def _maybe_hide_term_grep_box(self, gen: int) -> None:
        if self._closing or self._running or self._session_capture_mode:
            return
        if gen != self._term_grep_gen:
            return
        if hasattr(self, 'session_capture_box'):
            self.session_capture_box.hide()

    def _on_download_action_clicked(self) -> None:
        if self._downloading:
            self._cancel_remote_download(silent=False)
            return
        saved = str(self._download_saved_path or '').strip()
        folder = os.path.dirname(saved) if saved else ''
        if folder and os.path.isdir(folder):
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _cancel_remote_download(self, *, silent: bool = False) -> None:
        if not self._downloading:
            return
        ev = self._download_cancel_event
        if ev is not None:
            ev.set()
        with self._download_handles_lock:
            handles = list(self._download_handles)
            self._download_handles.clear()
        for h in reversed(handles):
            self._close_single_handle(h)
        if not silent and hasattr(self, 'download_progress_box'):
            zh = self.language == 'zh'
            self.download_title_label.setText('正在取消下载…' if zh else 'Cancelling download…')
            self.download_action_btn.setEnabled(False)

    def _on_download_finished(self, dl_gen: int, payload: dict) -> None:
        if dl_gen != self._download_gen or self._closing:
            return
        zh = self.language == 'zh'
        self._downloading = False
        self._download_cancel_event = None
        self._download_owner_client = None
        with self._download_handles_lock:
            self._download_handles.clear()
        name = self._download_target_name or ('文件' if zh else 'file')
        saved = str((payload or {}).get('local') or self._download_saved_path or '')
        self._download_saved_path = saved
        size = int((payload or {}).get('size') or 0)
        elapsed = int(max(0, round(time.monotonic() - self._download_started_at))) if self._download_started_at > 0 else 0
        size_txt = self._format_progress_bytes(size)
        self._download_loading_token = None
        if hasattr(self, 'download_progress_box'):
            self.download_progress_bar.setRange(0, 100)
            self.download_progress_bar.setValue(100)
            self.download_pct_label.setText('100%')
            self.download_title_label.setText(f'已下载 · {name}' if zh else f'Downloaded · {name}')
            self.download_meta_label.setText(
                f'{size_txt} · 耗时 {self._format_duration_short(elapsed)} · {saved}'
                if zh else
                f'{size_txt} · {self._format_duration_short(elapsed)} · {saved}'
            )
            self.download_action_btn.setText('打开目录' if zh else 'Open folder')
            self.download_action_btn.setEnabled(bool(saved))
            self.download_action_btn.show()
            self.download_close_btn.show()
            self.download_progress_box.show()
        self._console_append(f'[下载] {self._download_remote_path} -> {saved} ({size_txt})')
        if hasattr(self, 'remote_hint'):
            self.remote_hint.setText(f'已下载到：{saved}' if zh else f'Saved: {saved}')
        if not self._running:
            self.session_status.setText(f'已下载 {name}' if zh else f'Downloaded {name}')

    def _on_download_failed(self, dl_gen: int, message: str, cancelled: bool) -> None:
        if dl_gen != self._download_gen or self._closing:
            return
        zh = self.language == 'zh'
        self._downloading = False
        self._download_cancel_event = None
        self._download_owner_client = None
        with self._download_handles_lock:
            self._download_handles.clear()
        name = self._download_target_name or ('文件' if zh else 'file')
        self._download_loading_token = None
        if hasattr(self, 'download_progress_box'):
            self.download_progress_bar.setRange(0, 100)
            self.download_progress_bar.setValue(0)
            self.download_action_btn.hide()
            self.download_close_btn.show()
            if cancelled:
                self.download_pct_label.setText('已取消' if zh else 'Cancelled')
                self.download_title_label.setText(f'已取消下载 · {name}' if zh else f'Cancelled · {name}')
                self.download_meta_label.setText('已中止传输并清理未完成文件' if zh else 'Transfer stopped')
            else:
                self.download_pct_label.setText('失败' if zh else 'Failed')
                self.download_title_label.setText(f'下载失败 · {name}' if zh else f'Failed · {name}')
                self.download_meta_label.setText(str(message or ''))
            self.download_progress_box.show()
        if cancelled:
            self._console_append(f'[下载] 已取消：{self._download_remote_path}')
            if hasattr(self, 'remote_hint'):
                self.remote_hint.setText('已取消下载' if zh else 'Download cancelled')
        else:
            self._console_append(f'[ERROR] {message}')
            if self.isVisible():
                show_warning(self, 'PengTools', str(message or ('下载失败' if zh else 'Download failed')))
