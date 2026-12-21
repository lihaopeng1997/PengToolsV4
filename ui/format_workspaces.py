# -*- coding: utf-8 -*-
"""JSON 与 XML 多标签文档容器：支持新建/关闭/拖拽打开多文件/重命名/复制标签与双栏快捷对比。"""
from __future__ import annotations

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QHBoxLayout, QInputDialog, QMenu, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from ui.confirm_dialog import show_warning
from ui.design_system import apply_button
from ui.file_dialog import get_open_file_names
from ui.font_zoom import FontZoomGroup
from ui.json_diff_widget import JsonDiffWidget
from ui.json_viewer import JsonViewer
from ui.xml_diff_widget import XmlDiffWidget
from ui.xml_workspace import XmlWorkspace


def _read_text_file(path: str) -> str:
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'gbk'):
        try:
            with open(path, 'r', encoding=enc) as stream:
                return stream.read()
        except UnicodeDecodeError:
            continue
    with open(path, 'r', encoding='utf-8', errors='replace') as stream:
        return stream.read()


class _BaseMultiDocWorkspace(QWidget):
    """通用多标签文档容器基类（JSON / XML 复用）。"""

    _DOC_PREFIX = 'Doc'
    _DIALOG_KEY = 'format_doc_open'
    _FILE_FILTER_ZH = '所有文件 (*.*)'
    _FILE_FILTER_EN = 'All Files (*.*)'

    def __init__(self, language: str = 'zh', parent=None, *, zoom_group: FontZoomGroup | None = None):
        super().__init__(parent)
        self.language = language
        self._zoom_group = zoom_group
        self.setAcceptDrops(True)
        self._setup_shell()
        self.add_new_tab()
        self.set_language(language)

    def _setup_shell(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.doc_tabs = QTabWidget()
        self.doc_tabs.setObjectName('format-doc-tabs')
        self.doc_tabs.setDocumentMode(True)
        self.doc_tabs.setTabsClosable(True)
        self.doc_tabs.setMovable(True)
        self.doc_tabs.setElideMode(Qt.TextElideMode.ElideRight)
        self.doc_tabs.tabCloseRequested.connect(self._close_tab)

        tab_bar = self.doc_tabs.tabBar()
        tab_bar.setExpanding(False)
        tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tab_bar.customContextMenuRequested.connect(self._show_tab_context_menu)
        tab_bar.tabBarDoubleClicked.connect(self._rename_tab)

        # 右侧角标操作区：新建标签 + 打开文件（JSON 子类会追加「JSON 对比」）
        self._corner_host = QWidget(self.doc_tabs)
        self._corner_layout = QHBoxLayout(self._corner_host)
        self._corner_layout.setContentsMargins(6, 2, 2, 4)
        self._corner_layout.setSpacing(6)

        self.new_tab_btn = QPushButton()
        apply_button(self.new_tab_btn, 'ghost', compact=True)
        self.new_tab_btn.clicked.connect(lambda: self.add_new_tab())
        self._corner_layout.addWidget(self.new_tab_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.open_files_btn = QPushButton()
        apply_button(self.open_files_btn, 'ghost', compact=True, icon='folder-open', icon_size=14)
        self.open_files_btn.clicked.connect(self.open_files_dialog)
        self._corner_layout.addWidget(self.open_files_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._setup_extra_corner_actions(self._corner_layout)
        self.doc_tabs.setCornerWidget(self._corner_host, Qt.Corner.TopRightCorner)
        root.addWidget(self.doc_tabs, 1)

    def _setup_extra_corner_actions(self, _layout: QHBoxLayout) -> None:
        pass

    def _create_doc_widget(self) -> QWidget:
        raise NotImplementedError

    def _is_doc_widget(self, widget: QWidget) -> bool:
        return widget is not None

    def _is_doc_empty(self, widget: QWidget) -> bool:
        return True

    def _get_doc_text(self, widget: QWidget) -> str:
        return ''

    def _set_doc_text(self, widget: QWidget, text: str, *, auto_format: bool = True) -> None:
        raise NotImplementedError

    def _clear_doc(self, widget: QWidget) -> None:
        raise NotImplementedError

    def _existing_tab_titles(self) -> set[str]:
        return {
            self.doc_tabs.tabText(i).strip()
            for i in range(self.doc_tabs.count())
        }

    def _allocate_tab_title(self, prefix: str) -> str:
        """分配最小未占用的正整数序号（关闭旧页签后可顺位复用，且避免与重命名页签撞名）。"""
        existing = self._existing_tab_titles()
        seq = 1
        while f'{prefix} {seq}' in existing:
            seq += 1
        return f'{prefix} {seq}'

    def _next_default_title(self) -> str:
        return self._allocate_tab_title(self._DOC_PREFIX)

    def add_new_tab(self, *, title: str = '', text: str = '', auto_format: bool = True) -> QWidget:
        widget = self._create_doc_widget()
        label = (title or '').strip() or self._next_default_title()
        idx = self.doc_tabs.addTab(widget, label)
        self.doc_tabs.setTabToolTip(idx, label)
        self.doc_tabs.setCurrentIndex(idx)
        if text:
            self._set_doc_text(widget, text, auto_format=auto_format)
        return widget

    def _close_tab(self, index: int):
        if index < 0 or index >= self.doc_tabs.count():
            return
        widget = self.doc_tabs.widget(index)
        if self.doc_tabs.count() <= 1:
            if self._is_doc_widget(widget):
                self._clear_doc(widget)
                fresh_title = f'{self._DOC_PREFIX} 1'
                self.doc_tabs.setTabText(index, fresh_title)
                self.doc_tabs.setTabToolTip(index, fresh_title)
            else:
                self.doc_tabs.removeTab(index)
                if widget is not None:
                    widget.deleteLater()
                self.add_new_tab()
            return
        self.doc_tabs.removeTab(index)
        if widget is not None:
            widget.deleteLater()

    def _rename_tab(self, index: int):
        if index < 0 or index >= self.doc_tabs.count():
            return
        zh = self.language == 'zh'
        current = self.doc_tabs.tabText(index)
        new_name, ok = QInputDialog.getText(
            self,
            '重命名标签' if zh else 'Rename tab',
            '标签名称：' if zh else 'Tab name:',
            text=current,
        )
        if ok and new_name.strip():
            clean = new_name.strip()
            self.doc_tabs.setTabText(index, clean)
            self.doc_tabs.setTabToolTip(index, clean)

    def _duplicate_tab(self, index: int):
        if index < 0 or index >= self.doc_tabs.count():
            return
        widget = self.doc_tabs.widget(index)
        if not self._is_doc_widget(widget):
            return
        base_title = self.doc_tabs.tabText(index)
        suffix = ' 副本' if self.language == 'zh' else ' copy'
        self.add_new_tab(
            title=f'{base_title}{suffix}',
            text=self._get_doc_text(widget),
            auto_format=False,
        )

    def _close_other_tabs(self, keep_index: int):
        for i in range(self.doc_tabs.count() - 1, -1, -1):
            if i != keep_index:
                w = self.doc_tabs.widget(i)
                self.doc_tabs.removeTab(i)
                if w is not None:
                    w.deleteLater()

    def _append_extra_tab_menu_actions(self, menu: QMenu, index: int, widget: QWidget) -> None:
        pass

    def _show_tab_context_menu(self, pos):
        tab_bar = self.doc_tabs.tabBar()
        index = tab_bar.tabAt(pos)
        if index < 0:
            return
        widget = self.doc_tabs.widget(index)
        zh = self.language == 'zh'
        menu = QMenu(self)
        act_new = menu.addAction('新建标签' if zh else 'New tab')
        act_dup = menu.addAction('复制为新标签' if zh else 'Duplicate tab')
        act_dup.setEnabled(self._is_doc_widget(widget))
        act_rename = menu.addAction('重命名…' if zh else 'Rename…')
        self._append_extra_tab_menu_actions(menu, index, widget)
        menu.addSeparator()
        act_close_others = menu.addAction('关闭其他标签' if zh else 'Close other tabs')
        act_close_others.setEnabled(self.doc_tabs.count() > 1)
        act_close = menu.addAction('关闭当前标签' if zh else 'Close tab')

        chosen = menu.exec(tab_bar.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_new:
            self.add_new_tab()
        elif chosen is act_dup:
            self._duplicate_tab(index)
        elif chosen is act_rename:
            self._rename_tab(index)
        elif chosen is act_close_others:
            self._close_other_tabs(index)
        elif chosen is act_close:
            self._close_tab(index)

    def open_files_dialog(self):
        zh = self.language == 'zh'
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir(self._DIALOG_KEY)
        paths, _ = get_open_file_names(
            self,
            f'打开 {self._DOC_PREFIX} 文件（可多选）' if zh else f'Open {self._DOC_PREFIX} file(s)',
            start,
            self._FILE_FILTER_ZH if zh else self._FILE_FILTER_EN,
            language=self.language,
        )
        if not paths:
            return
        remember_dialog_path(self._DIALOG_KEY, paths[0])
        self.open_files(paths)

    def open_files(self, paths: list[str]) -> int:
        opened = 0
        for path in paths:
            if not path or not os.path.isfile(path):
                continue
            try:
                content = _read_text_file(path)
            except OSError as exc:
                show_warning(self, self._DOC_PREFIX, f'{os.path.basename(path)}：{exc}')
                continue
            self.open_text(content, title=os.path.basename(path), auto_format=True, tooltip=path)
            opened += 1
        return opened

    def open_text(
        self,
        text: str,
        *,
        title: str = '',
        auto_format: bool = True,
        tooltip: str = '',
    ) -> QWidget:
        """若当前文档页为空则复用，否则新建标签打开，避免覆盖用户已打开内容。"""
        cur = self.doc_tabs.currentWidget()
        if self._is_doc_widget(cur) and self._is_doc_empty(cur):
            idx = self.doc_tabs.currentIndex()
            if title:
                self.doc_tabs.setTabText(idx, title)
                self.doc_tabs.setTabToolTip(idx, tooltip or title)
            self._set_doc_text(cur, text, auto_format=auto_format)
            return cur
        widget = self.add_new_tab(title=title, text=text, auto_format=auto_format)
        if tooltip:
            idx = self.doc_tabs.indexOf(widget)
            if idx >= 0:
                self.doc_tabs.setTabToolTip(idx, tooltip)
        return widget

    def dragEnterEvent(self, event):
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            if any(u.isLocalFile() and os.path.isfile(u.toLocalFile()) for u in mime.urls()):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event):
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]
            if paths:
                event.acceptProposedAction()
                self.open_files(paths)
                return
        event.ignore()

    def set_language(self, language: str):
        self.language = language
        zh = language == 'zh'
        self.new_tab_btn.setText('+ 新建' if zh else '+ New')
        self.new_tab_btn.setToolTip(f'新建一个 {self._DOC_PREFIX} 标签页' if zh else f'Open a new {self._DOC_PREFIX} tab')
        self.open_files_btn.setText('打开文件' if zh else 'Open')
        self.open_files_btn.setToolTip(
            f'选择一个或多个本地 {self._DOC_PREFIX} 文件，每个文件独立打开一个标签页（也支持直接拖拽文件）'
            if zh else
            f'Open one or more {self._DOC_PREFIX} files in separate tabs (drag & drop supported)'
        )
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if w is not None and hasattr(w, 'set_language'):
                w.set_language(language)

    def set_zoom_group(self, group: FontZoomGroup | None) -> None:
        self._zoom_group = group
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if w is not None and hasattr(w, 'set_zoom_group'):
                w.set_zoom_group(group)


class JsonMultiTabWorkspace(_BaseMultiDocWorkspace):
    """JSON 多标签工作区：支持多个独立 JSON 查看标签 + 一键打开 JSON 对比标签。"""

    _DOC_PREFIX = 'JSON'
    _DIALOG_KEY = 'format_json_open'
    _FILE_FILTER_ZH = 'JSON 文件 (*.json *.jsonl *.txt);;所有文件 (*.*)'
    _FILE_FILTER_EN = 'JSON Files (*.json *.jsonl *.txt);;All Files (*.*)'

    def __init__(self, language: str = 'zh', parent=None, *, zoom_group: FontZoomGroup | None = None):
        super().__init__(language=language, parent=parent, zoom_group=zoom_group)

    def _setup_extra_corner_actions(self, layout: QHBoxLayout) -> None:
        self.diff_btn = QPushButton()
        apply_button(self.diff_btn, 'secondary', compact=True)
        self.diff_btn.clicked.connect(lambda: self.open_diff_tab())
        layout.addWidget(self.diff_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    def _create_doc_widget(self) -> QWidget:
        return JsonViewer(self.language, zoom_group=self._zoom_group)

    def _is_doc_widget(self, widget: QWidget) -> bool:
        return isinstance(widget, JsonViewer)

    def _is_doc_empty(self, widget: QWidget) -> bool:
        return isinstance(widget, JsonViewer) and not widget.plain_text().strip()

    def _get_doc_text(self, widget: QWidget) -> str:
        return widget.plain_text() if isinstance(widget, JsonViewer) else ''

    def _set_doc_text(self, widget: QWidget, text: str, *, auto_format: bool = True) -> None:
        if isinstance(widget, JsonViewer):
            widget.set_text(text, auto_format=auto_format)

    def _clear_doc(self, widget: QWidget) -> None:
        if isinstance(widget, JsonViewer):
            widget.clear()

    def active_viewer(self) -> JsonViewer:
        """返回当前活动的 JsonViewer；若当前处于对比页则返回首个已有 JSON 页或新建一页。"""
        cur = self.doc_tabs.currentWidget()
        if isinstance(cur, JsonViewer):
            return cur
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, JsonViewer):
                return w
        viewer = self.add_new_tab()
        assert isinstance(viewer, JsonViewer)
        return viewer

    def iter_json_tab_sources(self) -> list[tuple[str, str]]:
        sources: list[tuple[str, str]] = []
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, JsonViewer):
                sources.append((self.doc_tabs.tabText(idx), w.plain_text()))
        return sources

    def _find_latest_diff_tab(self) -> JsonDiffWidget | None:
        cur = self.doc_tabs.currentWidget()
        if isinstance(cur, JsonDiffWidget):
            return cur
        for idx in range(self.doc_tabs.count() - 1, -1, -1):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, JsonDiffWidget):
                return w
        return None

    def open_diff_tab(
        self,
        left_text: str = '',
        right_text: str = '',
        *,
        left_label: str = '',
        right_label: str = '',
        reuse_existing: bool = False,
    ) -> JsonDiffWidget:
        zh = self.language == 'zh'
        if reuse_existing:
            existing = self._find_latest_diff_tab()
            if existing is not None:
                self.doc_tabs.setCurrentWidget(existing)
                if left_text:
                    existing.set_left_text(
                        left_text,
                        source_label=left_label,
                        auto_compare=bool(existing.right_edit.toPlainText().strip()),
                    )
                if right_text:
                    existing.set_right_text(
                        right_text,
                        source_label=right_label,
                        auto_compare=bool(existing.left_edit.toPlainText().strip()),
                    )
                return existing

        # 若未显式传参，且当前已有 >=2 个有内容的 JSON 标签，自动预填前两个便于即点即比
        if not left_text and not right_text:
            non_empty = [(t, txt) for t, txt in self.iter_json_tab_sources() if (txt or '').strip()]
            if len(non_empty) >= 2:
                (left_label, left_text), (right_label, right_text) = non_empty[0], non_empty[1]
            elif len(non_empty) == 1:
                left_label, left_text = non_empty[0]

        prefix = 'JSON 对比' if zh else 'JSON Diff'
        title = self._allocate_tab_title(prefix)
        diff_widget = JsonDiffWidget(
            language=self.language,
            tab_source_provider=self.iter_json_tab_sources,
            parent=self,
            zoom_group=self._zoom_group,
        )
        idx = self.doc_tabs.addTab(diff_widget, title)
        self.doc_tabs.setTabToolTip(idx, title)
        self.doc_tabs.setCurrentIndex(idx)
        if left_text or right_text:
            diff_widget.set_texts(
                left_text,
                right_text,
                left_label=left_label,
                right_label=right_label,
                auto_compare=bool(left_text.strip() and right_text.strip()),
            )
        return diff_widget

    def _append_extra_tab_menu_actions(self, menu: QMenu, index: int, widget: QWidget) -> None:
        if not isinstance(widget, JsonViewer):
            return
        zh = self.language == 'zh'
        tab_title = self.doc_tabs.tabText(index).strip()
        menu.addSeparator()
        act_left = menu.addAction('发送到 JSON 对比左侧' if zh else 'Send to Diff Left')
        act_right = menu.addAction('发送到 JSON 对比右侧' if zh else 'Send to Diff Right')
        act_left.triggered.connect(
            lambda: self.open_diff_tab(left_text=widget.plain_text(), left_label=tab_title, reuse_existing=True)
        )
        act_right.triggered.connect(
            lambda: self.open_diff_tab(right_text=widget.plain_text(), right_label=tab_title, reuse_existing=True)
        )

    def set_language(self, language: str):
        super().set_language(language)
        zh = language == 'zh'
        # 切换中英文时同步默认命名的对比页签标题（保留用户自定义重命名）
        old_prefix = 'JSON Diff ' if zh else 'JSON 对比 '
        new_prefix = 'JSON 对比 ' if zh else 'JSON Diff '
        for idx in range(self.doc_tabs.count()):
            if isinstance(self.doc_tabs.widget(idx), JsonDiffWidget):
                cur_title = self.doc_tabs.tabText(idx)
                if cur_title.startswith(old_prefix) and cur_title[len(old_prefix):].isdigit():
                    renamed = f'{new_prefix}{cur_title[len(old_prefix):]}'
                    self.doc_tabs.setTabText(idx, renamed)
                    self.doc_tabs.setTabToolTip(idx, renamed)
        if hasattr(self, 'diff_btn'):
            self.diff_btn.setText('⇄ JSON 对比' if zh else '⇄ JSON Diff')
            self.diff_btn.setToolTip(
                '打开 JSON 双栏差异对比标签（高亮显示值/类型不一致、新增与缺失字段）'
                if zh else
                'Open side-by-side JSON diff tab with mismatch highlighting'
            )

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import editor_min_height
        min_h = editor_min_height()
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, JsonViewer) and getattr(w, 'text_edit', None) is not None:
                w.text_edit.setMinimumHeight(min_h)


class XmlMultiTabWorkspace(_BaseMultiDocWorkspace):
    """XML 多标签工作区：支持多个独立 XML 结构化查看标签 + 一键打开 XML 对比标签。"""

    _DOC_PREFIX = 'XML'
    _DIALOG_KEY = 'format_xml_open'
    _FILE_FILTER_ZH = 'XML 文件 (*.xml *.xsd *.xsl *.svg *.wsdl *.txt);;所有文件 (*.*)'
    _FILE_FILTER_EN = 'XML Files (*.xml *.xsd *.xsl *.svg *.wsdl *.txt);;All Files (*.*)'

    def _setup_extra_corner_actions(self, layout: QHBoxLayout) -> None:
        self.diff_btn = QPushButton()
        apply_button(self.diff_btn, 'secondary', compact=True)
        self.diff_btn.clicked.connect(lambda: self.open_diff_tab())
        layout.addWidget(self.diff_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    def _create_doc_widget(self) -> QWidget:
        return XmlWorkspace(self.language, zoom_group=self._zoom_group)

    def _is_doc_widget(self, widget: QWidget) -> bool:
        return isinstance(widget, XmlWorkspace)

    def _is_doc_empty(self, widget: QWidget) -> bool:
        return isinstance(widget, XmlWorkspace) and not widget.input_text().strip() and not widget.output_text().strip()

    def _get_doc_text(self, widget: QWidget) -> str:
        if not isinstance(widget, XmlWorkspace):
            return ''
        return widget.input_text() or widget.output_text()

    def _set_doc_text(self, widget: QWidget, text: str, *, auto_format: bool = True) -> None:
        if isinstance(widget, XmlWorkspace):
            widget.set_input_text(text, auto_format=auto_format)

    def _clear_doc(self, widget: QWidget) -> None:
        if isinstance(widget, XmlWorkspace):
            widget.clear()

    def active_workspace(self) -> XmlWorkspace:
        cur = self.doc_tabs.currentWidget()
        if isinstance(cur, XmlWorkspace):
            return cur
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, XmlWorkspace):
                return w
        ws = self.add_new_tab()
        assert isinstance(ws, XmlWorkspace)
        return ws

    def iter_xml_tab_sources(self) -> list[tuple[str, str]]:
        sources: list[tuple[str, str]] = []
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, XmlWorkspace):
                sources.append((self.doc_tabs.tabText(idx), w.plain_text()))
        return sources

    def _find_latest_diff_tab(self) -> XmlDiffWidget | None:
        cur = self.doc_tabs.currentWidget()
        if isinstance(cur, XmlDiffWidget):
            return cur
        for idx in range(self.doc_tabs.count() - 1, -1, -1):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, XmlDiffWidget):
                return w
        return None

    def open_diff_tab(
        self,
        left_text: str = '',
        right_text: str = '',
        *,
        left_label: str = '',
        right_label: str = '',
        reuse_existing: bool = False,
    ) -> XmlDiffWidget:
        zh = self.language == 'zh'
        if reuse_existing:
            existing = self._find_latest_diff_tab()
            if existing is not None:
                self.doc_tabs.setCurrentWidget(existing)
                if left_text:
                    existing.set_left_text(
                        left_text,
                        source_label=left_label,
                        auto_compare=bool(existing.right_edit.toPlainText().strip()),
                    )
                if right_text:
                    existing.set_right_text(
                        right_text,
                        source_label=right_label,
                        auto_compare=bool(existing.left_edit.toPlainText().strip()),
                    )
                return existing

        # 若未显式传参，且当前已有 >=2 个有内容的 XML 标签，自动预填前两个便于即点即比
        if not left_text and not right_text:
            non_empty = [(t, txt) for t, txt in self.iter_xml_tab_sources() if (txt or '').strip()]
            if len(non_empty) >= 2:
                (left_label, left_text), (right_label, right_text) = non_empty[0], non_empty[1]
            elif len(non_empty) == 1:
                left_label, left_text = non_empty[0]

        prefix = 'XML 对比' if zh else 'XML Diff'
        title = self._allocate_tab_title(prefix)
        diff_widget = XmlDiffWidget(
            language=self.language,
            tab_source_provider=self.iter_xml_tab_sources,
            parent=self,
            zoom_group=self._zoom_group,
        )
        idx = self.doc_tabs.addTab(diff_widget, title)
        self.doc_tabs.setTabToolTip(idx, title)
        self.doc_tabs.setCurrentIndex(idx)
        if left_text or right_text:
            diff_widget.set_texts(
                left_text,
                right_text,
                left_label=left_label,
                right_label=right_label,
                auto_compare=bool(left_text.strip() and right_text.strip()),
            )
        return diff_widget

    def _append_extra_tab_menu_actions(self, menu: QMenu, index: int, widget: QWidget) -> None:
        if not isinstance(widget, XmlWorkspace):
            return
        zh = self.language == 'zh'
        tab_title = self.doc_tabs.tabText(index).strip()
        menu.addSeparator()
        act_left = menu.addAction('发送到 XML 对比左侧' if zh else 'Send to XML Diff Left')
        act_right = menu.addAction('发送到 XML 对比右侧' if zh else 'Send to XML Diff Right')
        act_left.triggered.connect(
            lambda: self.open_diff_tab(left_text=widget.plain_text(), left_label=tab_title, reuse_existing=True)
        )
        act_right.triggered.connect(
            lambda: self.open_diff_tab(right_text=widget.plain_text(), right_label=tab_title, reuse_existing=True)
        )

    def set_language(self, language: str):
        super().set_language(language)
        zh = language == 'zh'
        old_prefix = 'XML Diff ' if zh else 'XML 对比 '
        new_prefix = 'XML 对比 ' if zh else 'XML Diff '
        for idx in range(self.doc_tabs.count()):
            if isinstance(self.doc_tabs.widget(idx), XmlDiffWidget):
                cur_title = self.doc_tabs.tabText(idx)
                if cur_title.startswith(old_prefix) and cur_title[len(old_prefix):].isdigit():
                    renamed = f'{new_prefix}{cur_title[len(old_prefix):]}'
                    self.doc_tabs.setTabText(idx, renamed)
                    self.doc_tabs.setTabToolTip(idx, renamed)
        if hasattr(self, 'diff_btn'):
            self.diff_btn.setText('⇄ XML 对比' if zh else '⇄ XML Diff')
            self.diff_btn.setToolTip(
                '打开 XML 双栏差异对比标签（高亮显示节点值、属性、类型/结构不一致及新增删除）'
                if zh else
                'Open side-by-side XML diff tab with mismatch highlighting'
            )

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import apply_splitter_orientation, editor_min_height
        min_h = editor_min_height()
        for idx in range(self.doc_tabs.count()):
            w = self.doc_tabs.widget(idx)
            if isinstance(w, XmlWorkspace):
                if getattr(w, 'text_edit', None) is not None:
                    w.text_edit.setMinimumHeight(min_h)
                if hasattr(w, 'splitter'):
                    apply_splitter_orientation(
                        w.splitter,
                        mode,
                        min_editor=120 if mode in ('compact', 'narrow') or low_height else min_h,
                    )
