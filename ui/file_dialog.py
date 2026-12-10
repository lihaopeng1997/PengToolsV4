# -*- coding: utf-8 -*-
"""Windows 资源管理器风格的全中文安全文件/文件夹选择对话框。

为什么不使用系统原生 IFileDialog：
本应用进程内嵌 QtWebEngine（Chromium），在 Windows 上直接调用进程内原生 COM
`IFileDialog` 会在确认选择文件夹/文件时偶发或必现主线程死锁及 `0x8001010e` 崩溃。
本模块基于 `QFileDialog`（`DontUseNativeDialog`）提供：
1. 双层全中文翻译（优先加载 Qt 官方 `qtbase_zh_CN.qm`，并常驻纯 Python 兜底翻译器，
   确保开发态与 PyInstaller 打包版均无任何英文残留）；
2. Windows 资源管理器布局：默认详细信息视图（名称 / 大小 / 类型 / 修改日期）、
   左侧快捷访问（此电脑 / 桌面 / 下载 / 文档 / 本机所有盘符）、隐藏文件夹模式冗余的
   「文件类型」行、主/次按钮视觉与 Prism 主题一致。
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import threading

from PyQt6.QtCore import (
    QAbstractProxyModel, QDir, QEvent, QEventLoop, QFileInfo, QLibraryInfo,
    QObject, QStandardPaths, QTimer, Qt, QTranslator, QUrl,
)
from PyQt6.QtGui import QFileSystemModel, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialogButtonBox,
    QFileDialog,
    QFileIconProvider,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QListView,
    QPushButton,
    QSplitter,
    QStyledItemDelegate,
    QToolButton,
    QToolTip,
    QTreeView,
    QWidget,
)

from ui import _win_native_dialog  # noqa: F401  (ensures PyInstaller bundles the helper)
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry
from ui.file_icons import file_type_icon, file_type_label

# 兜底中文翻译表：即使打包环境未携带 qtbase_zh_CN.qm，也保证对话框零英文
_ZH_EXACT: dict[tuple[str, str], str] = {
    # QFileDialog
    ('QFileDialog', 'Look in:'): '当前位置：',
    ('QFileDialog', 'Directory:'): '文件夹：',
    ('QFileDialog', 'File &name:'): '文件名：',
    ('QFileDialog', 'File name:'): '文件名：',
    ('QFileDialog', 'Files of type:'): '文件类型：',
    ('QFileDialog', 'Choose'): '选择文件夹',
    ('QFileDialog', '&Choose'): '选择文件夹',
    ('QFileDialog', 'Open'): '打开',
    ('QFileDialog', '&Open'): '打开',
    ('QFileDialog', 'Save'): '保存',
    ('QFileDialog', '&Save'): '保存',
    ('QFileDialog', 'Cancel'): '取消',
    ('QFileDialog', '&Cancel'): '取消',
    ('QFileDialog', 'Back'): '后退',
    ('QFileDialog', 'Forward'): '前进',
    ('QFileDialog', 'Parent Directory'): '返回上一级',
    ('QFileDialog', 'Create New Folder'): '新建文件夹',
    ('QFileDialog', 'New Folder'): '新建文件夹',
    ('QFileDialog', 'List View'): '列表视图',
    ('QFileDialog', 'Detail View'): '详细信息',
    ('QFileDialog', 'Show '): '显示 ',
    ('QFileDialog', 'Show &hidden files'): '显示隐藏文件',
    ('QFileDialog', 'Show hidden files'): '显示隐藏文件',
    ('QFileDialog', '&Rename'): '重命名',
    ('QFileDialog', 'Rename'): '重命名',
    ('QFileDialog', '&Delete'): '删除',
    ('QFileDialog', 'Delete'): '删除',
    ('QFileDialog', 'Remove'): '移除',
    ('QFileDialog', 'All Files (*)'): '所有文件 (*.*)',
    ('QFileDialog', 'All Files (*.*)'): '所有文件 (*.*)',
    ('QFileDialog', 'Directories'): '文件夹',
    ('QFileDialog', 'Find Directory'): '选择文件夹',
    ('QFileDialog', 'Drive'): '本地磁盘',
    ('QFileDialog', 'File'): '文件',
    ('QFileDialog', 'File Folder'): '文件夹',
    ('QFileDialog', 'Folder'): '文件夹',
    ('QFileDialog', 'Alias'): '快捷方式',
    ('QFileDialog', 'Shortcut'): '快捷方式',
    ('QFileDialog', 'Unknown'): '未知',
    ('QFileDialog', 'Computer'): '此电脑',
    ('QFileDialog', 'My Computer'): '此电脑',
    ('QFileDialog', 'Recent Places'): '最近访问',
    ('QFileDialog', 'Could not delete directory.'): '无法删除该文件夹。',
    ('QFileDialog', '%1\nDirectory not found.\nPlease verify the correct directory name was given.'):
        '%1\n找不到该文件夹。\n请核对文件夹名称是否正确。',
    ('QFileDialog', '%1\nFile not found.\nPlease verify the correct file name was given.'):
        '%1\n找不到该文件。\n请核对文件名是否正确。',
    ('QFileDialog', '%1 already exists.\nDo you want to replace it?'):
        '%1 已存在。\n是否要替换原文件？',
    ('QFileDialog', "Are you sure you want to delete '%1'?"):
        '确定要删除“%1”吗？',
    ('QFileDialog', '%1\nFile already exists.\nDo you want to replace it?'):
        '%1\n文件已存在。\n是否要替换原文件？',
    # QFileSystemModel / QDirModel
    ('QFileSystemModel', 'Name'): '名称',
    ('QFileSystemModel', 'Size'): '大小',
    ('QFileSystemModel', 'Type'): '类型',
    ('QFileSystemModel', 'Kind'): '类型',
    ('QFileSystemModel', 'Date Modified'): '修改日期',
    ('QFileSystemModel', 'Computer'): '此电脑',
    ('QFileSystemModel', 'My Computer'): '此电脑',
    ('QFileSystemModel', '%1 bytes'): '%1 字节',
    ('QFileSystemModel', '%1 byte(s)'): '%1 字节',
    ('QFileSystemModel', '%1 KB'): '%1 KB',
    ('QFileSystemModel', '%1 KiB'): '%1 KB',
    ('QFileSystemModel', '%1 MB'): '%1 MB',
    ('QFileSystemModel', '%1 MiB'): '%1 MB',
    ('QFileSystemModel', '%1 GB'): '%1 GB',
    ('QFileSystemModel', '%1 GiB'): '%1 GB',
    ('QFileSystemModel', '%1 TB'): '%1 TB',
    ('QFileSystemModel', '%1 TiB'): '%1 TB',
    ('QDirModel', 'Name'): '名称',
    ('QDirModel', 'Size'): '大小',
    ('QDirModel', 'Type'): '类型',
    ('QDirModel', 'Kind'): '类型',
    ('QDirModel', 'Date Modified'): '修改日期',
    ('QDirModel', 'Computer'): '此电脑',
    ('QDirModel', 'My Computer'): '此电脑',
    # QDialogButtonBox / QPlatformTheme
    ('QDialogButtonBox', 'OK'): '确定',
    ('QDialogButtonBox', '&OK'): '确定',
    ('QDialogButtonBox', 'Open'): '打开',
    ('QDialogButtonBox', '&Open'): '打开',
    ('QDialogButtonBox', 'Save'): '保存',
    ('QDialogButtonBox', '&Save'): '保存',
    ('QDialogButtonBox', 'Cancel'): '取消',
    ('QDialogButtonBox', '&Cancel'): '取消',
    ('QDialogButtonBox', 'Close'): '关闭',
    ('QDialogButtonBox', '&Close'): '关闭',
    ('QDialogButtonBox', 'Yes'): '是',
    ('QDialogButtonBox', '&Yes'): '是',
    ('QDialogButtonBox', 'No'): '否',
    ('QDialogButtonBox', '&No'): '否',
    ('QPlatformTheme', 'OK'): '确定',
    ('QPlatformTheme', '&OK'): '确定',
    ('QPlatformTheme', 'Open'): '打开',
    ('QPlatformTheme', '&Open'): '打开',
    ('QPlatformTheme', 'Save'): '保存',
    ('QPlatformTheme', '&Save'): '保存',
    ('QPlatformTheme', 'Cancel'): '取消',
    ('QPlatformTheme', '&Cancel'): '取消',
    ('QPlatformTheme', 'Yes'): '是',
    ('QPlatformTheme', '&Yes'): '是',
    ('QPlatformTheme', 'No'): '否',
    ('QPlatformTheme', '&No'): '否',
    ('QPlatformTheme', 'Close'): '关闭',
    ('QPlatformTheme', '&Close'): '关闭',
}

_ZH_SIDEBAR_NAME_MAP = {
    'computer': '此电脑',
    'my computer': '此电脑',
    'desktop': '桌面',
    'documents': '文档',
    'my documents': '文档',
    'downloads': '下载',
    'pictures': '图片',
    'music': '音乐',
    'videos': '视频',
    'home': '主目录',
}

_SINGLE_EXT_RE = re.compile(r'\(\*\.([A-Za-z0-9_]+)\)')


class _ZhFileDialogTranslator(QTranslator):
    """纯 Python 兜底中文翻译器，保障打包版缺少 .qm 时也不出现英文。"""

    def translate(self, context, sourceText, disambiguation=None, n=-1):  # noqa: N802
        ctx = str(context or '')
        src = str(sourceText or '')
        hit = _ZH_EXACT.get((ctx, src))
        if hit is not None:
            return hit
        if src.startswith('&'):
            hit = _ZH_EXACT.get((ctx, src[1:]))
            if hit is not None:
                return hit
        if ctx in ('QFileSystemModel', 'QFileDialog', 'QDirModel'):
            if src.endswith(' File'):
                ext = src[:-5].strip()
                return f'{ext} 文件' if ext else '文件'
        return ''


class _SidebarLabelDelegate(QStyledItemDelegate):
    """将侧栏英文系统目录名（Desktop / Documents / Downloads / Computer）映射为中文。"""

    def __init__(self, path_labels: dict[str, str], parent=None):
        super().__init__(parent)
        self._path_labels = path_labels

    def initStyleOption(self, option, index):  # noqa: N802
        super().initStyleOption(option, index)
        # Qt QSidebar 的 QUrlModel 将 URL 存在 Qt.ItemDataRole.UserRole + 1
        url = index.data(int(Qt.ItemDataRole.UserRole) + 1)
        if not isinstance(url, QUrl):
            url = index.data(Qt.ItemDataRole.UserRole)
        local_key = ''
        if isinstance(url, QUrl):
            if not url.isLocalFile() and url.scheme() == 'file':
                option.text = '此电脑'
                return
            local = url.toLocalFile()
            if local:
                local_key = os.path.normcase(os.path.normpath(local))
        if local_key and local_key in self._path_labels:
            option.text = self._path_labels[local_key]
            return
        lowered = str(option.text or '').strip().lower()
        if lowered in _ZH_SIDEBAR_NAME_MAP:
            option.text = _ZH_SIDEBAR_NAME_MAP[lowered]
        elif re.fullmatch(r'[A-Za-z]:[\\/]?', str(option.text or '').strip()):
            drive = str(option.text).strip()[0].upper()
            option.text = f'本地磁盘 ({drive}:)'


def _ensure_zh_translators() -> None:
    """为当前 QApplication 安装一次中文翻译器（官方 qtbase_zh_CN.qm + 纯 Python 兜底）。"""
    app = QApplication.instance()
    if app is None or getattr(app, '_pengtools_file_dialog_i18n_installed', False):
        return
    # 先装兜底翻译器，再装官方 .qm；Qt 按后装优先查找，官方词条优先、缺失或打包遗漏时由兜底补齐
    fallback = _ZhFileDialogTranslator(app)
    app.installTranslator(fallback)
    app._pengtools_file_dialog_fallback_tr = fallback

    candidates: list[str] = []
    try:
        qt_tr_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
        if qt_tr_dir:
            candidates.append(qt_tr_dir)
    except Exception:
        pass
    meipass = getattr(sys, '_MEIPASS', '')
    if meipass:
        candidates.append(os.path.join(meipass, 'PyQt6', 'Qt6', 'translations'))
        candidates.append(os.path.join(meipass, 'translations'))
    try:
        import PyQt6
        candidates.append(os.path.join(os.path.dirname(PyQt6.__file__), 'Qt6', 'translations'))
    except Exception:
        pass

    for folder in candidates:
        qm = os.path.join(folder, 'qtbase_zh_CN.qm')
        if os.path.isfile(qm):
            qt_tr = QTranslator(app)
            if qt_tr.load(qm):
                app.installTranslator(qt_tr)
                app._pengtools_qtbase_zh_tr = qt_tr
                break

    app._pengtools_file_dialog_i18n_installed = True


def _localize_filter(file_filter: str, *, zh: bool) -> str:
    raw = str(file_filter or '').strip()
    if not raw or not zh:
        return raw
    replacements = (
        (r'All [Ff]iles\s*\(\*(?:\.\*)?\)', '所有文件 (*.*)'),
        (r'Documents & Text\s*\(', '文档与文本 ('),
        (r'Image [Ff]iles\s*\(', '图片文件 ('),
        (r'Images\s*\(', '图片文件 ('),
        (r'Text [Ff]iles\s*\(', '文本文件 ('),
    )
    out = raw
    for pattern, repl in replacements:
        out = re.sub(pattern, repl, out)
    return out


def _resolve_initial_location(directory: str, *, is_dir_only: bool) -> tuple[str, str]:
    raw = str(directory or '').strip()
    if not raw:
        return os.path.expanduser('~'), ''
    if os.path.isdir(raw):
        return raw, ''
    if is_dir_only:
        cur = raw
        for _ in range(6):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            if os.path.isdir(parent):
                return parent, ''
            cur = parent
        return os.path.expanduser('~'), ''
    parent = os.path.dirname(raw)
    name = os.path.basename(raw)
    if parent and os.path.isdir(parent):
        return parent, name
    return os.path.expanduser('~'), name


def _build_windows_sidebar_urls(*, zh: bool) -> tuple[list[QUrl], dict[str, str]]:
    urls: list[QUrl] = []
    seen: set[str] = set()
    path_labels: dict[str, str] = {}

    # 顶部「此电脑」入口，便于在各磁盘分区间切换
    urls.append(QUrl('file:'))

    standard_entries = [
        (QStandardPaths.StandardLocation.DesktopLocation, '桌面' if zh else 'Desktop'),
        (QStandardPaths.StandardLocation.DownloadLocation, '下载' if zh else 'Downloads'),
        (QStandardPaths.StandardLocation.DocumentsLocation, '文档' if zh else 'Documents'),
        (QStandardPaths.StandardLocation.HomeLocation, '主目录' if zh else 'Home'),
    ]
    for loc, label in standard_entries:
        try:
            folder = QStandardPaths.writableLocation(loc)
        except Exception:
            folder = ''
        if folder and os.path.isdir(folder):
            norm = os.path.normcase(os.path.normpath(folder))
            if norm not in seen:
                seen.add(norm)
                urls.append(QUrl.fromLocalFile(folder))
                path_labels[norm] = label

    for drive in QDir.drives():
        root = drive.absoluteFilePath()
        if not root:
            continue
        norm = os.path.normcase(os.path.normpath(root))
        if norm not in seen:
            seen.add(norm)
            urls.append(QUrl.fromLocalFile(root))
            if zh and re.fullmatch(r'[A-Za-z]:[\\/]?', root):
                path_labels[norm] = f'本地磁盘 ({root[0].upper()}:)'

    return urls, path_labels


def _normalize_typed_path(raw: str) -> str:
    """规范化用户在地址栏输入/粘贴的路径（支持引号、file:// URL、~ 及环境变量）。"""
    text = str(raw or '').strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        return ''
    if text.lower().startswith('file://'):
        local = QUrl(text).toLocalFile()
        if local:
            text = local
    text = os.path.expandvars(os.path.expanduser(text))
    if re.fullmatch(r'[A-Za-z]:', text):
        return text + os.sep
    return os.path.normpath(text)


class _FastSafeFileIconProvider(QFileIconProvider):
    """Zero-COM icon & type provider: replaces slow Shell/MIME lookups in QFileSystemModel."""

    def __init__(self, *, zh: bool = True):
        super().__init__()
        self._zh = zh
        try:
            self.setOptions(QFileIconProvider.Option.DontUseCustomDirectoryIcons)
        except Exception:
            pass

    def icon(self, arg):  # noqa: N802
        if isinstance(arg, QFileInfo):
            if arg.isRoot():
                return super().icon(QFileIconProvider.IconType.Drive)
            return file_type_icon(arg.fileName(), is_dir=arg.isDir())
        if arg == QFileIconProvider.IconType.Folder:
            return file_type_icon('', is_dir=True)
        if arg == QFileIconProvider.IconType.File:
            return file_type_icon('', is_dir=False)
        return super().icon(arg)

    def type(self, info: QFileInfo) -> str:  # noqa: N802
        if info.isRoot():
            return '本地磁盘' if self._zh else 'Local Disk'
        return file_type_label(info.fileName(), is_dir=info.isDir(), zh=self._zh)


def _find_fs_model(dlg: QFileDialog) -> QFileSystemModel | None:
    tree = dlg.findChild(QTreeView, 'treeView')
    if tree is None:
        return None
    model = tree.model()
    while isinstance(model, QAbstractProxyModel):
        model = model.sourceModel()
    return model if isinstance(model, QFileSystemModel) else None


def _force_refresh_dialog(dlg: QFileDialog) -> None:
    """Force QFileSystemModel to re-read the current directory from disk."""
    cur_dir = dlg.directory().absolutePath()
    fs_model = _find_fs_model(dlg)
    if fs_model is not None:
        try:
            fs_model.setRootPath('')
            if cur_dir:
                fs_model.setRootPath(cur_dir)
        except Exception:
            pass
    # Toggling filter & re-entering directory nudges QFileDialog's proxy & view immediately
    try:
        flt = dlg.filter()
        dlg.setFilter(flt | QDir.Filter.NoDotAndDotDot)
        dlg.setFilter(flt)
    except Exception:
        pass
    if cur_dir and os.path.isdir(cur_dir):
        dlg.setDirectory(cur_dir)


class _AddressBarController(QObject):
    """为非原生 QFileDialog 提供可编辑的 Windows 资源管理器风格路径地址栏与强制刷新。"""

    def __init__(
        self,
        dlg: QFileDialog,
        path_edit: QLineEdit,
        go_btn: QPushButton,
        refresh_btn: QPushButton,
        *,
        zh: bool,
        dir_only: bool,
    ):
        super().__init__(dlg)
        self._dlg = dlg
        self._edit = path_edit
        self._go_btn = go_btn
        self._refresh_btn = refresh_btn
        self._zh = zh
        self._dir_only = dir_only
        self._edit.installEventFilter(self)
        self._edit.textEdited.connect(self._clear_error)
        self._edit.editingFinished.connect(self._auto_navigate_if_valid)
        self._go_btn.clicked.connect(self.navigate)
        self._refresh_btn.clicked.connect(self.refresh)
        self._dlg.directoryEntered.connect(self._sync_from_dir)
        self._sync_from_dir(self._dlg.directory().absolutePath())

        for seq in ('Ctrl+L', 'Alt+D'):
            sc = QShortcut(QKeySequence(seq), dlg)
            sc.activated.connect(self._focus_address)
        sc_refresh = QShortcut(QKeySequence('F5'), dlg)
        sc_refresh.activated.connect(self.refresh)

    def refresh(self) -> None:
        self._clear_error()
        _force_refresh_dialog(self._dlg)
        self._sync_from_dir(self._dlg.directory().absolutePath())

    def _focus_address(self) -> None:
        self._edit.setFocus()
        self._edit.selectAll()

    def _set_error(self, message: str) -> None:
        self._edit.setProperty('pathError', True)
        self._edit.style().unpolish(self._edit)
        self._edit.style().polish(self._edit)
        self._edit.setToolTip(message)
        try:
            pos = self._edit.mapToGlobal(self._edit.rect().bottomLeft())
            QToolTip.showText(pos, message, self._edit)
        except Exception:
            pass

    def _clear_error(self, *_args) -> None:
        if self._edit.property('pathError'):
            self._edit.setProperty('pathError', False)
            self._edit.style().unpolish(self._edit)
            self._edit.style().polish(self._edit)
            self._edit.setToolTip('')

    def _sync_from_dir(self, directory: str) -> None:
        self._clear_error()
        text = os.path.normpath(str(directory or '')) if directory else ''
        if text and self._edit.text() != text:
            self._edit.setText(text)

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self._edit and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.navigate()
                return True
        return super().eventFilter(obj, event)

    def _auto_navigate_if_valid(self) -> None:
        target = _normalize_typed_path(self._edit.text())
        if not target:
            return
        cur = os.path.normpath(self._dlg.directory().absolutePath())
        if os.path.normcase(target) == os.path.normcase(cur):
            return
        if os.path.isdir(target):
            self.navigate()
        elif not self._dir_only and os.path.isfile(target):
            self.navigate()
        elif (
            not self._dir_only
            and self._dlg.acceptMode() == QFileDialog.AcceptMode.AcceptSave
            and os.path.isdir(os.path.dirname(target))
            and os.path.basename(target)
        ):
            self.navigate()

    def navigate(self) -> bool:
        target = _normalize_typed_path(self._edit.text())
        if not target:
            self._sync_from_dir(self._dlg.directory().absolutePath())
            return False

        if os.path.isdir(target):
            self._clear_error()
            self._dlg.setDirectory(target)
            self._sync_from_dir(target)
            return True

        fn_edit = self._dlg.findChild(QLineEdit, 'fileNameEdit')
        if not self._dir_only and os.path.isfile(target):
            parent_dir = os.path.dirname(target)
            fname = os.path.basename(target)
            self._clear_error()
            if parent_dir and os.path.isdir(parent_dir):
                self._dlg.setDirectory(parent_dir)
                self._sync_from_dir(parent_dir)
            self._dlg.selectFile(fname)
            if fn_edit is not None:
                fn_edit.setText(fname)
                fn_edit.setFocus()
            return True

        if not self._dir_only and self._dlg.acceptMode() == QFileDialog.AcceptMode.AcceptSave:
            parent_dir = os.path.dirname(target)
            fname = os.path.basename(target)
            if parent_dir and os.path.isdir(parent_dir) and fname:
                self._clear_error()
                self._dlg.setDirectory(parent_dir)
                self._sync_from_dir(parent_dir)
                if fn_edit is not None:
                    fn_edit.setText(fname)
                    fn_edit.setFocus()
                return True

        self._set_error(
            f'找不到路径：{target}' if self._zh else f'Path not found: {target}'
        )
        return False


def _install_editable_address_bar(dlg: QFileDialog, *, zh: bool, dir_only: bool) -> None:
    """用可输入/粘贴路径的地址栏替换只读的 lookInCombo（保留原控件避免破坏 Qt 内部信号）。"""
    grid = dlg.layout()
    if not isinstance(grid, QGridLayout):
        return
    row0_item = grid.itemAtPosition(0, 1)
    hbox = row0_item.layout() if row0_item is not None else None
    if not isinstance(hbox, QHBoxLayout):
        return
    look_in = dlg.findChild(QComboBox, 'lookInCombo')
    if look_in is not None:
        look_in.hide()

    path_edit = QLineEdit(dlg)
    path_edit.setObjectName('fileDialogPathEdit')
    path_edit.setClearButtonEnabled(True)
    path_edit.setPlaceholderText(
        '输入或粘贴文件夹/文件路径（支持 file://），按回车跳转'
        if zh else
        'Type or paste a path (file:// supported) and press Enter'
    )
    go_btn = QPushButton('转到' if zh else 'Go', dlg)
    go_btn.setObjectName('fileDialogGoBtn')
    apply_button(go_btn, 'secondary', compact=True)
    go_btn.setAutoDefault(False)
    go_btn.setDefault(False)
    go_btn.setFixedHeight(28)
    go_btn.setMinimumWidth(48)

    refresh_btn = QPushButton('刷新' if zh else 'Refresh', dlg)
    refresh_btn.setObjectName('fileDialogRefreshBtn')
    apply_button(refresh_btn, 'secondary', compact=True)
    refresh_btn.setAutoDefault(False)
    refresh_btn.setDefault(False)
    refresh_btn.setFixedHeight(28)
    refresh_btn.setMinimumWidth(48)
    refresh_btn.setToolTip('重新扫描当前目录 (F5)' if zh else 'Rescan current directory (F5)')

    hbox.insertWidget(0, path_edit, 1)
    hbox.insertWidget(1, go_btn, 0)
    hbox.insertWidget(2, refresh_btn, 0)
    dlg._pengtools_address_ctrl = _AddressBarController(
        dlg, path_edit, go_btn, refresh_btn, zh=zh, dir_only=dir_only,
    )


def _apply_windows_explorer_polish(
    dlg: QFileDialog,
    *,
    zh: bool,
    dir_only: bool,
    accept_text: str,
) -> None:
    dlg.setObjectName('pengtools-file-dialog')
    dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
    dlg.setOption(QFileDialog.Option.DontUseCustomDirectoryIcons, True)
    if dir_only:
        dlg.setOption(QFileDialog.Option.ShowDirsOnly, True)
    if not hasattr(dlg, '_pengtools_icon_provider'):
        icon_provider = _FastSafeFileIconProvider(zh=zh)
        dlg._pengtools_icon_provider = icon_provider
        dlg.setIconProvider(icon_provider)
    fs_model = _find_fs_model(dlg)
    if fs_model is not None:
        try:
            fs_model.setOption(QFileSystemModel.Option.DontResolveSymlinks, True)
        except Exception:
            pass
    dlg.setViewMode(QFileDialog.ViewMode.Detail)
    clamp_dialog_geometry(dlg, 860, 560, min_width=700, min_height=460)

    if zh:
        dlg.setLabelText(QFileDialog.DialogLabel.LookIn, '当前位置：')
        dlg.setLabelText(
            QFileDialog.DialogLabel.FileName,
            '文件夹：' if dir_only else '文件名：',
        )
        dlg.setLabelText(QFileDialog.DialogLabel.FileType, '文件类型：')
        dlg.setLabelText(QFileDialog.DialogLabel.Accept, accept_text)
        dlg.setLabelText(QFileDialog.DialogLabel.Reject, '取消')
    else:
        dlg.setLabelText(QFileDialog.DialogLabel.Accept, accept_text)

    _install_editable_address_bar(dlg, zh=zh, dir_only=dir_only)

    urls, path_labels = _build_windows_sidebar_urls(zh=zh)
    if urls:
        dlg.setSidebarUrls(urls)

    sidebar = dlg.findChild(QListView, 'sidebar')
    if sidebar is not None:
        sidebar.setMinimumWidth(156)
        sidebar.setMaximumWidth(230)
        sidebar.setSpacing(2)
        if zh:
            sidebar.setItemDelegate(_SidebarLabelDelegate(path_labels, sidebar))

    splitter = dlg.findChild(QSplitter, 'splitter')
    if splitter is not None:
        splitter.setSizes([176, 650])

    tree = dlg.findChild(QTreeView, 'treeView')
    if tree is not None:
        tree.setUniformRowHeights(True)
        tree.setSortingEnabled(True)
        header = tree.header()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            tree.setColumnWidth(0, 360)
            if tree.model() is not None and tree.model().columnCount() >= 4:
                if dir_only:
                    tree.setColumnHidden(1, True)
                else:
                    tree.setColumnWidth(1, 90)
                tree.setColumnWidth(2, 110)
                header.setStretchLastSection(True)

    # 文件夹选择模式下，隐藏底部无意义的「文件类型: 所有文件」行，贴近 Windows 资源管理器
    if dir_only:
        for obj_name in ('fileTypeLabel', 'fileTypeCombo'):
            child = dlg.findChild(QWidget, obj_name)
            if child is not None:
                child.hide()
        fn_edit = dlg.findChild(QLineEdit, 'fileNameEdit')
        if fn_edit is not None and zh:
            fn_edit.setPlaceholderText('留空即选择当前位置，或点选/输入子文件夹名称')

    if zh:
        tooltips = {
            'backButton': '后退',
            'forwardButton': '前进',
            'toParentButton': '返回上一级',
            'newFolderButton': '新建文件夹',
            'listModeButton': '列表视图',
            'detailModeButton': '详细信息',
        }
        for obj_name, tip in tooltips.items():
            btn = dlg.findChild(QToolButton, obj_name)
            if btn is not None:
                btn.setToolTip(tip)

    box = dlg.findChild(QDialogButtonBox, 'buttonBox')
    if box is not None:
        accept_btn = (
            box.button(QDialogButtonBox.StandardButton.Open)
            or box.button(QDialogButtonBox.StandardButton.Save)
            or box.button(QDialogButtonBox.StandardButton.Ok)
        )
        reject_btn = box.button(QDialogButtonBox.StandardButton.Cancel)
        if accept_btn is not None:
            accept_btn.setText(accept_text)
            apply_button(accept_btn, 'primary')
            accept_btn.setMinimumWidth(96)
        if reject_btn is not None:
            if zh:
                reject_btn.setText('取消')
            apply_button(reject_btn, 'secondary')
            reject_btn.setMinimumWidth(84)

    dlg.setStyleSheet(
        """
        QFileDialog#pengtools-file-dialog QLineEdit#fileDialogPathEdit {
            background: #FFFFFF;
            color: #262438;
            border: 1px solid #DCD6EC;
            border-radius: 7px;
            padding: 0px 8px;
            min-height: 28px;
            max-height: 28px;
        }
        QFileDialog#pengtools-file-dialog QLineEdit#fileDialogPathEdit:focus {
            border: 2px solid #6C58D9;
            padding: 0px 7px;
        }
        QFileDialog#pengtools-file-dialog QLineEdit#fileDialogPathEdit[pathError="true"] {
            border: 1.5px solid #DC2626;
            background: #FFF8F8;
        }
        QFileDialog#pengtools-file-dialog QToolButton {
            min-width: 32px;
            max-width: 32px;
            min-height: 32px;
            max-height: 32px;
            border: 1px solid transparent;
            border-radius: 7px;
            padding: 4px;
            background: transparent;
        }
        QFileDialog#pengtools-file-dialog QToolButton:hover {
            background: #EFEBF8;
            border-color: #DDD6F0;
        }
        QFileDialog#pengtools-file-dialog QToolButton:checked {
            background: #E8E1FA;
            border-color: #C7B9F0;
        }
        QFileDialog#pengtools-file-dialog QListView#sidebar {
            background: #F6F4FB;
            border: 1px solid #E6E1F2;
            border-radius: 10px;
            padding: 6px 4px;
            outline: none;
        }
        QFileDialog#pengtools-file-dialog QListView#sidebar::item {
            min-height: 28px;
            padding: 2px 8px;
            border-radius: 7px;
        }
        QFileDialog#pengtools-file-dialog QTreeView#treeView,
        QFileDialog#pengtools-file-dialog QListView#listView {
            background: #FFFFFF;
            border: 1px solid #E6E1F2;
            border-radius: 10px;
            outline: none;
        }
        QFileDialog#pengtools-file-dialog QTreeView#treeView::item {
            min-height: 26px;
            padding: 2px 6px;
        }
        QFileDialog#pengtools-file-dialog QHeaderView::section {
            background: #FAF9FD;
            color: #5C5773;
            border: none;
            border-bottom: 1px solid #E8E4F2;
            padding: 6px 8px;
            font-weight: 600;
        }
        """
    )


def _new_safe_file_dialog(
    parent: QWidget | None,
    caption: str,
    start_dir: str,
    localized_filter: str = '',
    *,
    zh: bool = True,
) -> QFileDialog:
    """Create a QFileDialog with non-native and safe-icon flags set BEFORE directory init.

    Setting DontUseNativeDialog + DontUseCustomDirectoryIcons + zero-COM icon provider
    immediately prevents Windows COM IFileDialog / Shell extension / MIME probing inside
    Chromium/QtWebEngine processes.
    """
    dlg = QFileDialog(parent)
    dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
    dlg.setOption(QFileDialog.Option.DontUseCustomDirectoryIcons, True)
    icon_provider = _FastSafeFileIconProvider(zh=zh)
    dlg._pengtools_icon_provider = icon_provider
    dlg.setIconProvider(icon_provider)
    fs_model = _find_fs_model(dlg)
    if fs_model is not None:
        try:
            fs_model.setOption(QFileSystemModel.Option.DontResolveSymlinks, True)
        except Exception:
            pass
    dlg.setWindowTitle(caption)
    if localized_filter:
        dlg.setNameFilter(localized_filter)
    if start_dir and os.path.isdir(start_dir):
        dlg.setDirectory(start_dir)
    return dlg


def _should_use_native_win_subprocess() -> bool:
    """Use isolated Win32 IFileDialog helper on Windows desktop; keep Qt dialog in offscreen tests."""
    if sys.platform != 'win32':
        return False
    if os.environ.get('PENGTOOLS_DISABLE_NATIVE_DIALOG') == '1':
        return False
    if os.environ.get('QT_QPA_PLATFORM', '').strip().lower() == 'offscreen':
        return False
    return True


def _native_helper_command() -> tuple[list[str], str | None]:
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--win-file-dialog'], None
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable, '-m', 'ui._win_native_dialog'], project_root


def _resolve_owner_hwnd(parent: QWidget | None) -> int:
    try:
        win = parent.window() if parent is not None else QApplication.activeWindow()
        if win is not None and win.isVisible():
            return int(win.winId())
    except Exception:
        pass
    return 0


def _run_win_native_dialog(
    parent: QWidget | None,
    *,
    mode: str,
    title: str,
    start_dir: str,
    preselect: str = '',
    file_filter: str = '',
    confirm_overwrite: bool = True,
) -> dict | None:
    """Launch pure-Win32 native Explorer dialog in a clean child process without blocking Qt painting.

    Returns parsed response dict on success, or None if the helper could not run
    (caller then falls back transparently to non-native QFileDialog).
    """
    if not _should_use_native_win_subprocess():
        return None

    cmd, helper_cwd = _native_helper_command()
    owner_hwnd = _resolve_owner_hwnd(parent)
    payload = json.dumps(
        {
            'mode': mode,
            'title': title,
            'start_dir': start_dir,
            'preselect': preselect,
            'file_filter': file_filter,
            'confirm_overwrite': bool(confirm_overwrite),
            'owner_hwnd': owner_hwnd,
        },
        ensure_ascii=False,
    ).encode('utf-8')

    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=helper_cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
    except Exception:
        return None

    try:
        ctypes.windll.user32.AllowSetForegroundWindow(int(proc.pid))
    except Exception:
        pass

    holder: dict[str, object] = {'done': False, 'stdout': b'', 'error': None}

    def _communicate() -> None:
        try:
            out, _err = proc.communicate(payload)
            holder['stdout'] = out or b''
        except Exception as exc:
            holder['error'] = exc
        finally:
            holder['done'] = True

    waiter = threading.Thread(target=_communicate, name='win-file-dialog-waiter', daemon=True)
    waiter.start()

    loop = QEventLoop()
    poller = QTimer()
    poller.setInterval(20)

    def _poll() -> None:
        if holder['done']:
            poller.stop()
            loop.quit()

    poller.timeout.connect(_poll)
    poller.start()
    try:
        loop.exec()
    finally:
        poller.stop()
        # Defensive re-enable in case the child exited abnormally while owner_hwnd was disabled
        if owner_hwnd:
            try:
                ctypes.windll.user32.EnableWindow(ctypes.c_void_p(owner_hwnd), True)
            except Exception:
                pass
        try:
            win = parent.window() if parent is not None else QApplication.activeWindow()
            if win is not None and win.isVisible():
                win.raise_()
                win.activateWindow()
        except Exception:
            pass

    if holder['error'] is not None or proc.returncode not in (0, None):
        return None
    raw_out = holder['stdout']
    if not isinstance(raw_out, (bytes, bytearray)) or not raw_out.strip():
        return None
    try:
        result = json.loads(raw_out.decode('utf-8'))
    except Exception:
        return None
    if not isinstance(result, dict) or not result.get('ok'):
        return None
    return result


def get_existing_directory(
    parent: QWidget | None,
    caption: str,
    directory: str = '',
    *,
    language: str = 'zh',
) -> str:
    """选择已有文件夹（优先独立进程 Windows 原生资源管理器对话框，失败时自动回退 Qt 弹窗）。"""
    zh = str(language or 'zh').lower() == 'zh'
    start_dir, _ = _resolve_initial_location(directory, is_dir_only=True)
    title = caption or ('选择文件夹' if zh else 'Select folder')
    native = _run_win_native_dialog(
        parent, mode='dir', title=title, start_dir=start_dir,
    )
    if native is not None:
        paths = native.get('paths') or []
        return str(paths[0]) if (native.get('accepted') and paths) else ''

    if zh:
        _ensure_zh_translators()
    dlg = _new_safe_file_dialog(parent, title, start_dir, zh=zh)
    dlg.setFileMode(QFileDialog.FileMode.Directory)
    dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
    _apply_windows_explorer_polish(
        dlg,
        zh=zh,
        dir_only=True,
        accept_text='选择文件夹' if zh else 'Select Folder',
    )
    if dlg.exec() != QFileDialog.DialogCode.Accepted:
        return ''
    selected = dlg.selectedFiles()
    return str(selected[0]) if selected else ''


def get_open_file_name(
    parent: QWidget | None,
    caption: str,
    directory: str = '',
    file_filter: str = '',
    *,
    language: str = 'zh',
) -> tuple[str, str]:
    """选择单个文件打开（优先独立进程 Windows 原生资源管理器对话框，失败时自动回退 Qt 弹窗）。"""
    zh = str(language or 'zh').lower() == 'zh'
    start_dir, preselect = _resolve_initial_location(directory, is_dir_only=False)
    localized_filter = _localize_filter(file_filter, zh=zh)
    title = caption or ('打开文件' if zh else 'Open file')
    native = _run_win_native_dialog(
        parent,
        mode='open',
        title=title,
        start_dir=start_dir,
        preselect=preselect,
        file_filter=localized_filter,
    )
    if native is not None:
        paths = native.get('paths') or []
        if native.get('accepted') and paths:
            return str(paths[0]), str(native.get('selected_filter') or '')
        return '', ''

    if zh:
        _ensure_zh_translators()
    dlg = _new_safe_file_dialog(
        parent, title, start_dir, localized_filter, zh=zh,
    )
    dlg.setFileMode(QFileDialog.FileMode.ExistingFile)
    dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
    if preselect:
        dlg.selectFile(preselect)
    _apply_windows_explorer_polish(
        dlg,
        zh=zh,
        dir_only=False,
        accept_text='打开' if zh else 'Open',
    )
    if dlg.exec() != QFileDialog.DialogCode.Accepted:
        return '', ''
    selected = dlg.selectedFiles()
    return (str(selected[0]) if selected else ''), dlg.selectedNameFilter()


def get_open_file_names(
    parent: QWidget | None,
    caption: str,
    directory: str = '',
    file_filter: str = '',
    *,
    language: str = 'zh',
) -> tuple[list[str], str]:
    """选择多个文件打开（优先独立进程 Windows 原生资源管理器对话框，失败时自动回退 Qt 弹窗）。"""
    zh = str(language or 'zh').lower() == 'zh'
    start_dir, preselect = _resolve_initial_location(directory, is_dir_only=False)
    localized_filter = _localize_filter(file_filter, zh=zh)
    title = caption or ('选择文件' if zh else 'Select files')
    native = _run_win_native_dialog(
        parent,
        mode='open_multi',
        title=title,
        start_dir=start_dir,
        preselect=preselect,
        file_filter=localized_filter,
    )
    if native is not None:
        paths = [str(p) for p in (native.get('paths') or []) if p]
        if native.get('accepted') and paths:
            return paths, str(native.get('selected_filter') or '')
        return [], ''

    if zh:
        _ensure_zh_translators()
    dlg = _new_safe_file_dialog(
        parent, title, start_dir, localized_filter, zh=zh,
    )
    dlg.setFileMode(QFileDialog.FileMode.ExistingFiles)
    dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
    if preselect:
        dlg.selectFile(preselect)
    _apply_windows_explorer_polish(
        dlg,
        zh=zh,
        dir_only=False,
        accept_text='打开' if zh else 'Open',
    )
    if dlg.exec() != QFileDialog.DialogCode.Accepted:
        return [], ''
    return [str(p) for p in dlg.selectedFiles()], dlg.selectedNameFilter()


def get_save_file_name(
    parent: QWidget | None,
    caption: str,
    directory: str = '',
    file_filter: str = '',
    *,
    language: str = 'zh',
    confirm_overwrite: bool = True,
) -> tuple[str, str]:
    """选择保存文件路径（优先独立进程 Windows 原生资源管理器对话框，失败时自动回退 Qt 弹窗）。"""
    zh = str(language or 'zh').lower() == 'zh'
    start_dir, preselect = _resolve_initial_location(directory, is_dir_only=False)
    localized_filter = _localize_filter(file_filter, zh=zh)
    title = caption or ('保存文件' if zh else 'Save file')
    native = _run_win_native_dialog(
        parent,
        mode='save',
        title=title,
        start_dir=start_dir,
        preselect=preselect,
        file_filter=localized_filter,
        confirm_overwrite=confirm_overwrite,
    )
    if native is not None:
        paths = native.get('paths') or []
        if native.get('accepted') and paths:
            return str(paths[0]), str(native.get('selected_filter') or '')
        return '', ''

    if zh:
        _ensure_zh_translators()
    dlg = _new_safe_file_dialog(
        parent, title, start_dir, localized_filter, zh=zh,
    )
    dlg.setFileMode(QFileDialog.FileMode.AnyFile)
    dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
    if not confirm_overwrite:
        dlg.setOption(QFileDialog.Option.DontConfirmOverwrite, True)
    if preselect:
        dlg.selectFile(preselect)
    if localized_filter:
        first_group = localized_filter.split(';;', 1)[0]
        ext_match = _SINGLE_EXT_RE.findall(first_group)
        if len(ext_match) == 1:
            dlg.setDefaultSuffix(ext_match[0])
    _apply_windows_explorer_polish(
        dlg,
        zh=zh,
        dir_only=False,
        accept_text='保存' if zh else 'Save',
    )
    if dlg.exec() != QFileDialog.DialogCode.Accepted:
        return '', ''
    selected = dlg.selectedFiles()
    return (str(selected[0]) if selected else ''), dlg.selectedNameFilter()
