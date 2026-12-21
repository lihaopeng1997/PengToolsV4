# -*- coding: utf-8 -*-
"""XML 结构化工作区：语法高亮格式化文本 + 字段名/类型/值树 + 子节点表 + XPath 双向联动。"""

from __future__ import annotations

from dataclasses import dataclass, field
import re

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, QTimer, Qt
from PyQt6.QtGui import QColor, QTextCursor
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton,
    QSplitter, QTableView, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from tools.xml_formatter import (
    XmlTreeNode,
    format_xml_with_tree,
    map_raw_xml_element_lines,
    minify_xml_text,
    normalize_xml_input,
)
from ui.confirm_dialog import show_warning
from ui.design_system import apply_button, apply_list_header, mono_font
from ui.field_metrics import size_enum_combo, size_line
from ui.foldable_text_edit import FoldablePlainTextEdit
from ui.font_zoom import FontZoomController, FontZoomGroup
from ui.search_highlight import (
    apply_text_match_index,
    collect_literal_spans,
    ensure_text_pos_unfolded,
    focus_tree_item,
    paint_tree_item,
)
from ui.splitter_prefs import install_splitter_prefs
from ui.syntax_highlighters import XmlSyntaxHighlighter
from ui.table_utils import autofit_columns

# 与 JsonViewer 保持一致的列宽、节点上限与类型色彩体系
_KEY_COL_MIN = 150
_KEY_COL_DEFAULT = 260
_KEY_COL_MAX_AUTO = 520
_TYPE_COL_DEFAULT = 84
_VALUE_PREVIEW_MAX = 280
_NODE_LIMIT = 20_000
_NODE_ROLE = Qt.ItemDataRole.UserRole + 1

_TYPE_COLORS = {
    'element': '#6C58D9',
    'attr': '#0891B2',
    'string': '#047857',
    'number': '#1D4ED8',
    'boolean': '#B45309',
    'cdata': '#B45309',
    'empty': '#94A3B8',
}


def _preview(value: str) -> str:
    return value if len(value) <= _VALUE_PREVIEW_MAX else value[:_VALUE_PREVIEW_MAX - 1] + '…'


@dataclass
class _FlatXmlNode:
    """扁平化 XML 树节点，便于 O(1) 索引、懒加载子节点与双向光标定位。"""

    parent: int | None
    display_name: str
    tag: str
    xpath: str
    node_kind: str
    value: str
    raw_xml: str
    start_line: int
    end_line: int
    elem_count: int = 0
    attr_count: int = 0
    children: list[int] = field(default_factory=list)

    def display_value(self, language: str = 'zh') -> str:
        zh = language == 'zh'
        if self.node_kind == 'element':
            parts: list[str] = []
            if self.elem_count:
                parts.append(f'{self.elem_count} 子节点' if zh else f'{self.elem_count} children')
            if self.attr_count:
                parts.append(f'{self.attr_count} 属性' if zh else f'{self.attr_count} attrs')
            return '{' + ' · '.join(parts) + '}' if parts else '{0}'
        if self.node_kind == 'empty':
            return '(空)' if zh else '(empty)'
        return self.value


def _flatten_xml_tree(
    root_node: XmlTreeNode | None,
    raw_lines: list[tuple[str, int, int]] | None = None,
) -> list[_FlatXmlNode]:
    """将递归 XmlTreeNode 转为扁平列表；若提供 raw_lines 则回填原始文本精确行号。"""
    if root_node is None:
        return []
    nodes: list[_FlatXmlNode] = []
    elem_indices: list[int] = []

    def _visit(node: XmlTreeNode, parent_idx: int | None) -> int:
        idx = len(nodes)
        flat = _FlatXmlNode(
            parent=parent_idx,
            display_name=node.display_name,
            tag=node.tag,
            xpath=node.xpath,
            node_kind=node.node_kind,
            value=node.value,
            raw_xml=node.raw_xml,
            start_line=node.start_line,
            end_line=node.end_line,
            elem_count=node.elem_count,
            attr_count=node.attr_count,
        )
        nodes.append(flat)
        if node.node_kind != 'attr':
            elem_indices.append(idx)
        for child in node.children:
            cidx = _visit(child, idx)
            flat.children.append(cidx)
        return idx

    _visit(root_node, None)

    if raw_lines and len(raw_lines) == len(elem_indices):
        if all(nodes[eidx].tag == raw_lines[i][0] for i, eidx in enumerate(elem_indices)):
            for i, eidx in enumerate(elem_indices):
                _tag, s_line, e_line = raw_lines[i]
                enode = nodes[eidx]
                enode.start_line = s_line
                enode.end_line = e_line
                for cidx in enode.children:
                    if nodes[cidx].node_kind == 'attr':
                        nodes[cidx].start_line = s_line
                        nodes[cidx].end_line = s_line
    return nodes


class _XmlChildTableModel(QAbstractTableModel):
    """右侧下方“当前节点直接子项/属性”三列表格（子字段名 | 类型 | 值）。"""

    def __init__(self, workspace: 'XmlWorkspace'):
        super().__init__(workspace)
        self._workspace = workspace
        self._children: list[int] = []

    def set_children(self, children: list[int]):
        self.beginResetModel()
        self._children = list(children)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._children)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 3

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            labels = ('子字段名', '类型', '值') if self._workspace.language == 'zh' else ('Child field', 'Type', 'Value')
            return labels[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= len(self._children):
            return None
        node = self._workspace._nodes[self._children[row]]
        col = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return _preview(node.display_name)
            if col == 1:
                return node.node_kind
            return _preview(node.display_value(self._workspace.language))

        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 0:
                return f'{node.display_name}\n{node.xpath}'
            if col == 1:
                return node.node_kind
            return node.display_value(self._workspace.language)

        if role == Qt.ItemDataRole.ForegroundRole:
            type_color = QColor(_TYPE_COLORS.get(node.node_kind, '#615D73'))
            if col == 0:
                return QColor('#0F5A6E') if node.node_kind == 'attr' else QColor('#262438')
            if col == 1:
                return type_color
            if node.node_kind == 'element':
                return QColor('#7C7691')
            if node.node_kind == 'empty':
                return QColor('#94A3B8')
            if node.node_kind in ('number', 'boolean'):
                return type_color
            return QColor('#334155')

        if role == Qt.ItemDataRole.FontRole:
            font = self._workspace.child_table.font()
            if col == 0 and node.node_kind == 'element':
                font.setBold(True)
                return font
            if col == 2 and node.node_kind == 'empty':
                font.setItalic(True)
                return font
            return None

        return None

    def child_at(self, row: int) -> int:
        return self._children[row]


class XmlWorkspace(QWidget):
    """参考 JsonViewer 的 XML 文本 + 字段名/类型/值结构树 + 子节点表联动工作区。"""

    def __init__(self, language: str = 'zh', *, zoom_group: FontZoomGroup | None = None):
        super().__init__()
        self.setObjectName('xml-workspace')
        self.language = language
        self._zoom = FontZoomController(self, group=zoom_group, language=language)
        self._nodes: list[_FlatXmlNode] = []
        self._items: dict[int, QTreeWidgetItem] = {}
        self._truncated = False
        self._syncing = False
        self._setting_text = False
        self._last_formatted_text = ''
        self._last_error: str | None = None

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(180)
        self._refresh_timer.timeout.connect(self._refresh_from_editor)

        # 搜索：文本模式为 (start, end) 列表；树模式为 _nodes 索引列表
        self._matches: list = []
        self._match_index = -1
        self._search_mode = 'text'  # 'text' | 'tree'
        self._text_spans: list[tuple[int, int]] = []
        self._painted_indices: set[int] = set()

        self._setup_ui()
        self.set_language(language)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)

        # 顶栏第一行：格式化/压缩/去转义/缩进 + 文本/树搜索（统一 28px，与 JsonViewer 对齐）
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        self.format_btn = QPushButton()
        apply_button(self.format_btn, 'primary', compact=True, icon='xml', icon_size=14)
        self.format_btn.clicked.connect(self._format)
        toolbar.addWidget(self.format_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.minify_btn = QPushButton()
        apply_button(self.minify_btn, 'secondary', compact=True, icon='collapse', icon_size=14)
        self.minify_btn.clicked.connect(self._minify)
        toolbar.addWidget(self.minify_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.normalize_btn = QPushButton()
        apply_button(self.normalize_btn, 'secondary', compact=True)
        self.normalize_btn.clicked.connect(self._normalize_only)
        toolbar.addWidget(self.normalize_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.indent_combo = QComboBox()
        self.indent_combo.setObjectName('xml-indent-combo')
        self.indent_combo.setProperty('compactField', True)
        self.indent_combo.addItem('2 空格', '  ')
        self.indent_combo.addItem('4 空格', '    ')
        size_enum_combo(self.indent_combo, min_w=86, max_w=112)
        self.indent_combo.currentIndexChanged.connect(self._on_indent_changed)
        toolbar.addWidget(self.indent_combo, 0, Qt.AlignmentFlag.AlignVCenter)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName('xml-search')
        self.search_edit.setProperty('compactField', True)
        size_line(self.search_edit, 'search')
        self.search_edit.setMinimumWidth(140)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._search)
        self.search_edit.returnPressed.connect(self._next_match)
        toolbar.addWidget(self.search_edit, 1, Qt.AlignmentFlag.AlignVCenter)

        self.search_scope = QComboBox()
        self.search_scope.setProperty('compactField', True)
        self.search_scope.addItems(['', ''])
        self.search_scope.currentIndexChanged.connect(lambda: self._search(self.search_edit.text()))
        toolbar.addWidget(self.search_scope, 0, Qt.AlignmentFlag.AlignVCenter)

        self.search_prev_btn = QPushButton()
        apply_button(self.search_prev_btn, 'ghost', compact=True)
        self.search_prev_btn.clicked.connect(self._prev_match)
        toolbar.addWidget(self.search_prev_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.search_next_btn = QPushButton()
        apply_button(self.search_next_btn, 'ghost', compact=True)
        self.search_next_btn.clicked.connect(self._next_match)
        toolbar.addWidget(self.search_next_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.search_status = QLabel('0 / 0')
        self.search_status.setObjectName('xml-search-status')
        toolbar.addWidget(self.search_status, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(toolbar)

        # 顶栏第二行：XPath 节点路径 + 复制路径 + 自动换行 + 全部展开/折叠 + 缩略图
        second = QHBoxLayout()
        second.setSpacing(8)

        self.path_caption = QLabel()
        self.path_caption.setObjectName('xml-path-caption')
        second.addWidget(self.path_caption, 0, Qt.AlignmentFlag.AlignVCenter)

        self.path_value = QLineEdit('/')
        self.path_value.setObjectName('xml-path')
        self.path_value.setProperty('compactField', True)
        self.path_value.setReadOnly(True)
        size_line(self.path_value, 'path')
        second.addWidget(self.path_value, 1, Qt.AlignmentFlag.AlignVCenter)

        self.copy_path_btn = QPushButton()
        apply_button(self.copy_path_btn, 'ghost', compact=True)
        self.copy_path_btn.clicked.connect(lambda: self._copy_text(self.path_value.text()))
        second.addWidget(self.copy_path_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.wrap_check = QCheckBox()
        self.wrap_check.setObjectName('xml-wrap-check')
        self.wrap_check.setFixedHeight(28)
        self.wrap_check.toggled.connect(self._apply_wrap)
        second.addWidget(self.wrap_check, 0, Qt.AlignmentFlag.AlignVCenter)

        self.expand_btn = QPushButton()
        apply_button(self.expand_btn, 'ghost', compact=True, icon='expand', icon_size=14)
        self.expand_btn.clicked.connect(self._expand_all)
        second.addWidget(self.expand_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.collapse_btn = QPushButton()
        apply_button(self.collapse_btn, 'ghost', compact=True, icon='collapse', icon_size=14)
        self.collapse_btn.clicked.connect(self._collapse_all)
        second.addWidget(self.collapse_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.glance_btn = QPushButton()
        apply_button(self.glance_btn, 'ghost', compact=True)
        self.glance_btn.setCheckable(True)
        self.glance_btn.setChecked(True)
        self.glance_btn.toggled.connect(self._toggle_glance)
        second.addWidget(self.glance_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.zoom_bar = self._zoom.build_toolbar_widget(self)
        second.addWidget(self.zoom_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(second)

        # 主区：左格式化/可编辑 XML 文本（行号+语法高亮+缩进引导+折叠+缩略图） | 右结构树 + 子节点表
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName('xml-splitter')
        self.splitter.setHandleWidth(12)
        self.splitter.setProperty('prismGutter', True)
        self.splitter.setChildrenCollapsible(False)

        self.text_edit = FoldablePlainTextEdit(fold_mode='indent', glance=True, show_line_numbers=True)
        self.text_edit.setObjectName('xml-output')
        self.text_edit.setReadOnly(False)
        self.text_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text_edit.setFont(mono_font())
        self.text_edit.set_indent_guide_step(2)
        self._xml_highlighter = XmlSyntaxHighlighter(self.text_edit.document())
        self.text_edit.textChanged.connect(self._on_text_changed)
        self.text_edit.cursorPositionChanged.connect(self._on_text_cursor)
        self.text_edit.selectionChanged.connect(self._on_text_cursor)
        self.splitter.addWidget(self.text_edit)

        # 兼容旧调用方访问 input_edit / output_edit
        self.input_edit = self.text_edit
        self.output_edit = self.text_edit

        self.tree = QTreeWidget()
        self.tree.setObjectName('xml-tree')
        self.tree.setColumnCount(3)
        self.tree.setAlternatingRowColors(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(16)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.tree.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.tree.setWordWrap(False)

        header = self.tree.header()
        header.setObjectName('xml-tree-header')
        try:
            apply_list_header(header)
        except Exception:
            pass
        header.setSectionsMovable(False)
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(64)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(0, _KEY_COL_DEFAULT)
        self.tree.setColumnWidth(1, _TYPE_COL_DEFAULT)
        self.tree.setColumnWidth(2, 340)
        header.sectionResized.connect(self._on_tree_section_resized)

        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.currentItemChanged.connect(self._on_current_item_changed)
        self.tree.itemDoubleClicked.connect(self._copy_item_value)
        self.tree.itemExpanded.connect(self._load_children)
        self.tree.itemClicked.connect(lambda item, _col: self._locate_text(item))

        self.child_table = QTableView()
        self.child_table.setObjectName('xml-children')
        self.child_table.setAlternatingRowColors(True)
        self.child_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.child_table.verticalHeader().hide()
        self._child_model = _XmlChildTableModel(self)
        self.child_table.setModel(self._child_model)
        self._zoom.register(self.text_edit, mono=True)
        self._zoom.register(self.tree)
        self._zoom.register(self.child_table)
        autofit_columns(self.child_table).configure({0: _KEY_COL_MIN, 1: 72}, minimum=True)
        self.child_table.doubleClicked.connect(self._on_child_table_double_clicked)

        self.details_splitter = QSplitter(Qt.Orientation.Vertical)
        self.details_splitter.setChildrenCollapsible(False)
        self.details_splitter.setHandleWidth(10)
        self.details_splitter.setProperty('prismGutter', True)
        self.details_splitter.addWidget(self.tree)
        self.details_splitter.addWidget(self.child_table)
        self.details_splitter.setSizes([420, 180])

        self.splitter.addWidget(self.details_splitter)
        self.splitter.setSizes([520, 480])
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 1)
        install_splitter_prefs(
            self.splitter,
            defaults=[520, 480],
            page_id='format-tools',
            tab_id='xml-structured',
            min_sizes=[260, 260],
            accessible_name='格式工具 XML 文本与结构树分隔',
        )
        layout.addWidget(self.splitter, 1)

        self.limit_hint = QLabel()
        self.limit_hint.setObjectName('field-hint')
        self.limit_hint.setWordWrap(True)
        self.limit_hint.hide()
        layout.addWidget(self.limit_hint)

        # 底栏：状态提示 + 粘贴 + 清空 + 复制全部
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.status_label = QLabel()
        self.status_label.setObjectName('field-hint')
        self.status_label.setWordWrap(True)
        footer.addWidget(self.status_label, 1)

        self.paste_btn = QPushButton()
        apply_button(self.paste_btn, 'secondary', compact=True, icon='edit', icon_size=14)
        self.paste_btn.clicked.connect(self._paste_input)
        footer.addWidget(self.paste_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.clear_all_btn = QPushButton()
        apply_button(self.clear_all_btn, 'ghost', compact=True, icon='delete', icon_size=14)
        self.clear_all_btn.clicked.connect(self.clear)
        footer.addWidget(self.clear_all_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.copy_btn = QPushButton()
        apply_button(self.copy_btn, 'secondary', compact=True, icon='copy', icon_size=14)
        self.copy_btn.clicked.connect(self._copy_output)
        footer.addWidget(self.copy_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(footer)

    def _current_indent(self) -> str:
        val = self.indent_combo.currentData()
        return val if isinstance(val, str) and val else '  '

    def _on_indent_changed(self):
        step = len(self._current_indent())
        self.text_edit.set_indent_guide_step(step)
        if self.text_edit.toPlainText().strip() and self._last_error is None:
            self._format()

    def set_language(self, language: str):
        self.language = language
        zh = language == 'zh'
        self.format_btn.setText('一键格式化' if zh else 'Format')
        self.format_btn.setToolTip(
            '清洗外层引号与转义、校验并美化缩进（同步生成右侧字段名/类型/值结构树）'
            if zh else
            'Normalize, validate, pretty-print XML and build the structure tree'
        )
        self.minify_btn.setText('压缩单行' if zh else 'Minify')
        self.minify_btn.setToolTip(
            '去除缩进与冗余换行，生成紧凑单行 XML' if zh else 'Minify XML into a compact single line'
        )
        self.normalize_btn.setText('去转义' if zh else 'Unescape')
        self.normalize_btn.setToolTip(
            '仅清洗外层双引号与常见 \\n / \\" 转义，不做缩进格式化'
            if zh else
            'Strip outer quotes and common escapes without re-indenting'
        )
        self.indent_combo.setItemText(0, '2 空格' if zh else '2 spaces')
        self.indent_combo.setItemText(1, '4 空格' if zh else '4 spaces')
        self.search_edit.setPlaceholderText('搜索（回车下一个）' if zh else 'Search (Enter = next)')
        self.search_scope.setItemText(0, '文本' if zh else 'Text')
        self.search_scope.setItemText(1, '树' if zh else 'Tree')
        self.search_scope.setAccessibleName('搜索范围' if zh else 'Search scope')
        self.search_prev_btn.setText('上一条' if zh else 'Prev')
        self.search_next_btn.setText('下一条' if zh else 'Next')
        self.search_prev_btn.setToolTip('上一个匹配' if zh else 'Previous match')
        self.search_next_btn.setToolTip('下一个匹配' if zh else 'Next match')

        self.path_caption.setText('节点路径' if zh else 'XPath')
        self.copy_path_btn.setText('复制路径' if zh else 'Copy XPath')
        self.wrap_check.setText('自动换行' if zh else 'Wrap')
        self.expand_btn.setText('全部展开' if zh else 'Expand all')
        self.expand_btn.setToolTip('展开左侧折叠块与右侧结构树' if zh else 'Expand text folds and tree nodes')
        self.collapse_btn.setText('全部折叠' if zh else 'Collapse all')
        self.collapse_btn.setToolTip('折叠左侧可折叠块与右侧结构树' if zh else 'Collapse text folds and tree nodes')
        self.glance_btn.setText('缩略图' if zh else 'Minimap')
        self.glance_btn.setToolTip(
            '右侧 CodeGlance 风格缩略导航：点击跳转，拖拽视口滚动，拖左边调宽度'
            if zh else
            'CodeGlance minimap: click to jump, drag viewport, resize from left edge'
        )
        self._zoom.set_language(language)

        self.tree.setHeaderLabels(['字段名', '类型', '值'] if zh else ['Field', 'Type', 'Value'])
        self.tree.headerItem().setToolTip(
            0, '标签名或 @属性名（可拖动列宽 · 横向滚动看深层路径）' if zh else 'Tag or @attribute (drag to resize)'
        )
        self.tree.headerItem().setToolTip(
            1, '节点类型：element / attr / string / number / boolean / cdata / empty' if zh else 'Node kind'
        )
        self.tree.headerItem().setToolTip(
            2, '叶子值或子节点/属性摘要（双击叶子直接复制）' if zh else 'Value or container summary (double-click leaf to copy)'
        )
        self.child_table.setAccessibleName('选中节点的直接子项与属性' if zh else 'Selected node children and attributes')
        self._child_model.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, 2)

        self.paste_btn.setText('粘贴' if zh else 'Paste')
        self.clear_all_btn.setText('清空' if zh else 'Clear')
        self.copy_btn.setText('复制全部' if zh else 'Copy all')
        self.text_edit.setPlaceholderText(
            '粘贴 XML 后一键格式化；支持外层引号、\\n / \\" 转义与 GBK 声明。右侧自动展示「字段名 / 类型 / 值」层级树与子节点表。'
            if zh else
            'Paste XML then format; supports outer quotes, escapes, and GBK declarations. Structure tree and child table update on the right.'
        )

        # 语言切换时刷新树容器摘要与状态文案
        if self._nodes:
            for idx, item in self._items.items():
                node = self._nodes[idx]
                if node.node_kind in ('element', 'empty'):
                    val = node.display_value(self.language)
                    item.setText(2, _preview(val))
                    item.setToolTip(2, val)
            self._child_model.layoutChanged.emit()
        self._update_limit_hint()
        self._update_search_status()
        self._update_status_banner()

    # —— 兼容外部读写接口 ——

    def set_text(self, text: str, *, auto_format: bool = True) -> bool:
        self._refresh_timer.stop()
        raw = str(text or '')
        if not raw.strip():
            self._set_editor_plain_text('')
            self._apply_parsed_document('', None, False, None, exact_lines=True)
            return True

        indent = self._current_indent()
        try:
            formatted, root_node, _xpath_map, truncated = format_xml_with_tree(
                raw,
                indent=indent,
                node_limit=_NODE_LIMIT,
            )
            error = None
        except ValueError as exc:
            formatted, root_node, truncated, error = raw, None, False, str(exc)

        display_text = formatted if (error is None and auto_format) else raw.replace('\r\n', '\n').replace('\r', '\n')
        exact = (error is None and display_text == formatted)
        self._set_editor_plain_text(display_text)
        self._apply_parsed_document(display_text, root_node, truncated, error, exact_lines=exact)
        return error is None

    def set_input_text(self, text: str, *, auto_format: bool = False) -> bool:
        """外部灌入文本（例如接口排查/打开文件送入 XML）。"""
        return self.set_text(text, auto_format=auto_format)

    def plain_text(self) -> str:
        return self.text_edit.toPlainText()

    def input_text(self) -> str:
        return self.text_edit.toPlainText()

    def output_text(self) -> str:
        return self.text_edit.toPlainText()

    def clear(self):
        self._refresh_timer.stop()
        self._set_editor_plain_text('')
        self.search_edit.clear()
        self._apply_parsed_document('', None, False, None, exact_lines=True)

    # —— 编辑与解析同步 ——

    def _set_editor_plain_text(self, text: str):
        self._setting_text = True
        try:
            self.text_edit.set_indent_guide_step(len(self._current_indent()))
            self.text_edit.setPlainText(text)
            if text.strip():
                self.text_edit.rebuild_folds(expand_all=True)
            self.text_edit.moveCursor(QTextCursor.MoveOperation.Start)
        finally:
            self._setting_text = False

    def _on_text_changed(self):
        if not self._setting_text:
            self._refresh_timer.start()

    def _refresh_from_editor(self):
        text = self.text_edit.toPlainText()
        if not text.strip():
            self._apply_parsed_document('', None, False, None, exact_lines=True)
            return
        try:
            formatted, root_node, _xpath_map, truncated = format_xml_with_tree(
                text,
                indent=self._current_indent(),
                node_limit=_NODE_LIMIT,
            )
            error = None
        except ValueError as exc:
            formatted, root_node, truncated, error = '', None, False, str(exc)
        exact = (error is None and text == formatted)
        self._apply_parsed_document(text, root_node, truncated, error, exact_lines=exact)
        if error is None:
            self._on_text_cursor()

    def _apply_parsed_document(
        self,
        editor_text: str,
        root_node: XmlTreeNode | None,
        truncated: bool,
        error: str | None,
        *,
        exact_lines: bool,
    ):
        self._last_error = error
        self._truncated = bool(truncated)
        self._last_formatted_text = editor_text if exact_lines else ''

        raw_lines = None if (exact_lines or root_node is None) else map_raw_xml_element_lines(editor_text)

        self._syncing = True
        try:
            self.tree.clear()
            self._child_model.set_children([])
            self.path_value.setText('/')
            self._items.clear()
            self._painted_indices.clear()
            self._nodes = _flatten_xml_tree(root_node, raw_lines=raw_lines) if error is None else []

            if self._nodes:
                root_item = self._add_item(0)
                # 默认展开根节点 1 层（若子节点适中），让字段名/类型/值层级立即可见
                if len(self._nodes[0].children) <= 200:
                    self._load_children(root_item)
                    root_item.setExpanded(True)
                self.tree.setCurrentItem(root_item)
                self.path_value.setText(self._nodes[0].xpath)
                self._child_model.set_children(self._nodes[0].children)
                self._fit_key_column()
        finally:
            self._syncing = False

        self._update_limit_hint()
        self._update_status_banner()
        if self.search_edit.text().strip():
            self._search(self.search_edit.text())
        else:
            self._clear_search_state()

    def _update_limit_hint(self):
        self.limit_hint.setText(
            f'结构树与子节点表最多展示 {_NODE_LIMIT:,} 个节点，其余内容可在左侧文本区查看。'
            if self.language == 'zh' else
            f'Tree and child table show up to {_NODE_LIMIT:,} nodes. See the text pane for the rest.'
        )
        self.limit_hint.setVisible(self._truncated)

    def _update_status_banner(self, override_msg: str | None = None, state: str | None = None):
        zh = self.language == 'zh'
        if override_msg is not None:
            self.status_label.setText(override_msg)
            self.status_label.setProperty('xmlStatus', state or 'ok')
            self._repolish_status()
            return

        text = self.text_edit.toPlainText()
        if not text.strip():
            self.status_label.setText(
                '等待粘贴 XML · 支持外层引号、转义反转义、字段结构树与多标签对比'
                if zh else
                'Waiting for XML · supports outer quotes, escapes, structure tree & diff'
            )
            self.status_label.setProperty('xmlStatus', 'idle')
            self._repolish_status()
            return

        if self._last_error is not None:
            self.status_label.setText(self._last_error)
            self.status_label.setProperty('xmlStatus', 'error')
            self._repolish_status()
            return

        count = len(self._nodes)
        folds = len(self.text_edit.fold_regions()) if hasattr(self.text_edit, 'fold_regions') else 0
        self.status_label.setText(
            f'XML 已识别 · {count} 个结构节点 · {self._stats(text)} · 可折叠 {folds} 处 · 双击叶子复制值'
            if zh else
            f'Valid XML · {count} nodes · {self._stats(text)} · {folds} folds · double-click leaf to copy'
        )
        self.status_label.setProperty('xmlStatus', 'ok')
        self._repolish_status()

    # —— 工具栏操作 ——

    def _apply_wrap(self, enabled: bool):
        mode = QPlainTextEdit.LineWrapMode.WidgetWidth if enabled else QPlainTextEdit.LineWrapMode.NoWrap
        self.text_edit.setLineWrapMode(mode)

    def _paste_input(self):
        text = QApplication.clipboard().text()
        if text:
            self.set_text(text, auto_format=True)

    def _normalize_only(self) -> bool:
        text = self.text_edit.toPlainText()
        try:
            cleaned = normalize_xml_input(text)
        except ValueError as exc:
            self._show_error(str(exc))
            return False
        self.set_text(cleaned, auto_format=False)
        zh = self.language == 'zh'
        self._update_status_banner(
            f'已去引号/反转义 · {self._stats(cleaned)} · 尚未重新缩进'
            if zh else
            f'Unescaped · {self._stats(cleaned)} · not re-indented',
            state='ok',
        )
        return True

    def _minify(self) -> bool:
        text = self.text_edit.toPlainText()
        try:
            compact = minify_xml_text(text)
        except ValueError as exc:
            self._show_error(str(exc))
            return False
        self.set_text(compact, auto_format=False)
        zh = self.language == 'zh'
        self._update_status_banner(
            f'已压缩单行 · {self._stats(compact)}' if zh else f'Minified · {self._stats(compact)}',
            state='ok',
        )
        return True

    def _format(self) -> bool:
        text = self.text_edit.toPlainText()
        indent = self._current_indent()
        try:
            formatted, root_node, _xpath_map, truncated = format_xml_with_tree(
                text,
                indent=indent,
                node_limit=_NODE_LIMIT,
            )
        except ValueError as exc:
            self._show_error(str(exc))
            return False
        self._set_editor_plain_text(formatted)
        self._apply_parsed_document(formatted, root_node, truncated, None, exact_lines=True)
        return True

    def _copy_output(self):
        text = self.text_edit.toPlainText()
        if text:
            self._copy_text(text)
            zh = self.language == 'zh'
            self._update_status_banner('已复制全部 XML 到剪贴板' if zh else 'Copied XML to clipboard', state='ok')

    def _show_error(self, message: str):
        zh = self.language == 'zh'
        show_warning(self, 'XML 工具' if zh else 'XML tools', message)
        self._last_error = message
        self._update_status_banner(message, state='error')
        line = self._parse_error_line(message)
        if line is not None:
            block = self.text_edit.document().findBlockByNumber(max(0, line - 1))
            if block.isValid():
                cursor = QTextCursor(block)
                self.text_edit.setTextCursor(cursor)
                self.text_edit.ensureCursorVisible()
                self.text_edit.setFocus()

    @staticmethod
    def _parse_error_line(message: str) -> int | None:
        match = re.search(r'第\s*(\d+)\s*行', message) or re.search(r'line\s*(\d+)', message, re.I)
        if not match:
            return None
        try:
            return int(match.group(1))
        except ValueError:
            return None

    # —— 结构树构建与交互（对齐 JsonViewer） ——

    def _fit_key_column(self):
        self.tree.resizeColumnToContents(0)
        width = max(_KEY_COL_DEFAULT, min(_KEY_COL_MAX_AUTO, self.tree.columnWidth(0) + 18))
        self.tree.blockSignals(True)
        self.tree.setColumnWidth(0, width)
        if self.tree.columnWidth(1) < _TYPE_COL_DEFAULT:
            self.tree.setColumnWidth(1, _TYPE_COL_DEFAULT)
        if self.tree.columnWidth(2) < 200:
            self.tree.setColumnWidth(2, 340)
        self.tree.blockSignals(False)

    def _on_tree_section_resized(self, index: int, _old: int, new_size: int):
        if index != 0 or new_size >= _KEY_COL_MIN:
            return
        header = self.tree.header()
        header.blockSignals(True)
        self.tree.setColumnWidth(0, _KEY_COL_MIN)
        header.blockSignals(False)

    def _build_item(self, index: int) -> QTreeWidgetItem:
        node = self._nodes[index]
        value = node.display_value(self.language)
        item = QTreeWidgetItem([node.display_name, node.node_kind, _preview(value)])
        item.setData(0, Qt.ItemDataRole.UserRole, node.xpath)
        item.setData(0, _NODE_ROLE, index)
        item.setToolTip(0, f'{node.display_name}\n{node.xpath}')
        item.setToolTip(1, node.node_kind)
        item.setToolTip(2, value)

        type_color = QColor(_TYPE_COLORS.get(node.node_kind, '#615D73'))
        item.setForeground(0, QColor('#0F5A6E') if node.node_kind == 'attr' else QColor('#262438'))
        item.setForeground(1, type_color)
        if node.node_kind == 'element':
            key_font = item.font(0)
            key_font.setBold(True)
            item.setFont(0, key_font)
            item.setForeground(2, QColor('#7C7691'))
        elif node.node_kind == 'empty':
            val_font = item.font(2)
            val_font.setItalic(True)
            item.setFont(2, val_font)
            item.setForeground(2, QColor('#94A3B8'))
        elif node.node_kind in ('number', 'boolean'):
            item.setForeground(2, type_color)
        else:
            item.setForeground(2, QColor('#334155'))

        if node.children:
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        self._items[index] = item
        return item

    def _add_item(self, index: int, parent: QTreeWidgetItem | None = None) -> QTreeWidgetItem:
        item = self._build_item(index)
        if parent is not None:
            parent.addChild(item)
        else:
            self.tree.addTopLevelItem(item)
        return item

    def _load_children(self, item: QTreeWidgetItem):
        if item.childCount():
            return
        idx = item.data(0, _NODE_ROLE)
        if idx is None or idx >= len(self._nodes):
            return
        children = self._nodes[idx].children
        if not children:
            return
        item.addChildren([self._build_item(cidx) for cidx in children])

    def _focus_node(self, index: int) -> QTreeWidgetItem | None:
        if index < 0 or index >= len(self._nodes):
            return None
        ancestors: list[int] = []
        parent = self._nodes[index].parent
        while parent is not None:
            ancestors.append(parent)
            parent = self._nodes[parent].parent
        for ancestor in reversed(ancestors):
            aitem = self._items.get(ancestor)
            if aitem is None:
                continue
            self._load_children(aitem)
            aitem.setExpanded(True)
        item = self._items.get(index)
        if item is not None:
            focus_tree_item(self.tree, item)
        return item

    def _on_child_table_double_clicked(self, model_index: QModelIndex):
        if not model_index.isValid():
            return
        idx = self._child_model.child_at(model_index.row())
        item = self._focus_node(idx)
        if item is not None:
            self._locate_text(item)

    def _on_current_item_changed(self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None):
        if current is None:
            self.path_value.setText('/')
            self._child_model.set_children([])
            return
        idx = current.data(0, _NODE_ROLE)
        if idx is None or idx >= len(self._nodes):
            return
        node = self._nodes[idx]
        self.path_value.setText(node.xpath)
        self._child_model.set_children(node.children)
        self._locate_text(current)

    def _locate_text(self, item: QTreeWidgetItem):
        if self._syncing or self._refresh_timer.isActive():
            return
        idx = item.data(0, _NODE_ROLE)
        if idx is None or idx >= len(self._nodes):
            return
        node = self._nodes[idx]
        doc = self.text_edit.document()
        if doc.blockCount() <= 0:
            return
        line_0 = max(0, min(doc.blockCount() - 1, node.start_line - 1))
        block = doc.findBlockByNumber(line_0)
        if not block.isValid():
            return
        btext = block.text()
        offset = len(btext) - len(btext.lstrip(' \t'))
        if node.node_kind == 'attr':
            attr_name = node.tag.lstrip('@')
            pos_in_line = btext.find(f'{attr_name}=')
            if pos_in_line >= 0:
                offset = pos_in_line
        position = block.position() + offset
        self._syncing = True
        try:
            ensure_text_pos_unfolded(self.text_edit, position)
            cursor = self.text_edit.textCursor()
            cursor.setPosition(position)
            self.text_edit.setTextCursor(cursor)
            self.text_edit.ensureCursorVisible()
        finally:
            self._syncing = False

    def _on_text_cursor(self):
        if self._syncing or not self._nodes or self._refresh_timer.isActive():
            return
        line_no = self.text_edit.textCursor().blockNumber() + 1
        best_idx = 0
        best_span = 10**9
        for idx, node in enumerate(self._nodes):
            if node.node_kind == 'attr':
                continue
            if node.start_line <= line_no <= node.end_line:
                span = node.end_line - node.start_line
                if span <= best_span:
                    best_span = span
                    best_idx = idx
        if self.tree.currentItem() is self._items.get(best_idx):
            return
        self._syncing = True
        try:
            self._focus_node(best_idx)
        finally:
            self._syncing = False

    def _copy_item_value(self, item: QTreeWidgetItem | None, _column: int = 0):
        if item is None:
            return
        idx = item.data(0, _NODE_ROLE)
        if idx is None or idx >= len(self._nodes):
            return
        node = self._nodes[idx]
        if node.node_kind != 'element':
            self._copy_text(node.value)
            zh = self.language == 'zh'
            self._update_status_banner(
                f'已复制 {node.display_name} 的值' if zh else f'Copied value of {node.display_name}',
                state='ok',
            )

    def _show_context_menu(self, position):
        item = self.tree.itemAt(position)
        if item is None:
            return
        idx = item.data(0, _NODE_ROLE)
        if idx is None or idx >= len(self._nodes):
            return
        node = self._nodes[idx]
        zh = self.language == 'zh'
        menu = QMenu(self)
        act_val = menu.addAction('复制节点值' if zh else 'Copy node value')
        act_xml = menu.addAction('复制节点 XML' if zh else 'Copy node XML')
        act_xpath = menu.addAction('复制 XPath' if zh else 'Copy XPath')
        menu.addSeparator()
        act_expand = menu.addAction('展开此节点' if zh else 'Expand this node')
        act_collapse = menu.addAction('折叠此节点' if zh else 'Collapse this node')
        has_kids = bool(node.children)
        act_expand.setEnabled(has_kids)
        act_collapse.setEnabled(has_kids)

        chosen = menu.exec(self.tree.viewport().mapToGlobal(position))
        if chosen is None or self._items.get(idx) is not item:
            return
        if chosen is act_val:
            self._copy_text(node.value if node.node_kind != 'element' else node.raw_xml)
        elif chosen is act_xml:
            self._copy_text(node.raw_xml)
        elif chosen is act_xpath:
            self._copy_text(node.xpath)
        elif chosen is act_expand:
            self._set_expanded_recursive(item, True)
        elif chosen is act_collapse:
            self._set_expanded_recursive(item, False)

    def _set_expanded_recursive(self, item: QTreeWidgetItem, expanded: bool):
        self.tree.setUpdatesEnabled(False)
        try:
            pending = [item]
            while pending:
                cur = pending.pop()
                if expanded:
                    self._load_children(cur)
                cur.setExpanded(expanded)
                pending.extend(cur.child(i) for i in range(cur.childCount()))
        finally:
            self.tree.setUpdatesEnabled(True)

    def _expand_all(self):
        if hasattr(self.text_edit, 'expand_all_folds'):
            self.text_edit.expand_all_folds()
        if self.tree.topLevelItemCount():
            self._set_expanded_recursive(self.tree.topLevelItem(0), True)
            self._fit_key_column()

    def _collapse_all(self):
        if hasattr(self.text_edit, 'collapse_all_folds'):
            self.text_edit.collapse_all_folds()
        self.tree.collapseAll()
        if self.tree.topLevelItemCount():
            self.tree.topLevelItem(0).setExpanded(False)

    def _toggle_glance(self, checked: bool):
        if hasattr(self.text_edit, 'set_glance_visible'):
            self.text_edit.set_glance_visible(bool(checked))

    # —— 搜索（文本 / 树双模式，与 JsonViewer 一致） ——

    def _clear_painted_tree_items(self):
        if not self._painted_indices:
            return
        for idx in self._painted_indices:
            item = self._items.get(idx)
            if item is not None:
                paint_tree_item(item, matched=False)
        self._painted_indices.clear()

    def _clear_search_state(self):
        self._clear_painted_tree_items()
        self.text_edit.set_search_selections([])
        self._matches = []
        self._match_index = -1
        self._text_spans = []
        self._update_search_status()

    def _search(self, query: str = ''):
        self.tree.setUpdatesEnabled(False)
        try:
            self._clear_painted_tree_items()
            self.text_edit.set_search_selections([])
            self._matches = []
            self._match_index = -1
            self._text_spans = []
            self._search_mode = 'text' if self.search_scope.currentIndex() == 0 else 'tree'
            needle = (query if query is not None else self.search_edit.text()).strip()
            if needle and self._search_mode == 'text':
                self._text_spans = collect_literal_spans(self.text_edit, needle)
                self._matches = self._text_spans
            elif needle:
                folded = needle.casefold()
                matches: list[int] = []
                for idx, node in enumerate(self._nodes):
                    if (
                        folded in node.display_name.casefold()
                        or folded in node.xpath.casefold()
                        or folded in node.node_kind.casefold()
                        or folded in node.display_value(self.language).casefold()
                    ):
                        matches.append(idx)
                self._matches = matches
                painted = 0
                for idx in matches:
                    item = self._items.get(idx)
                    if item is not None:
                        paint_tree_item(item, matched=True)
                        self._painted_indices.add(idx)
                        painted += 1
                        if painted >= 300:
                            break

            if self._matches:
                self._match_index = 0
                self._focus_match(take_focus=False)
            self._update_search_status()
        finally:
            self.tree.setUpdatesEnabled(True)

    def _update_search_status(self):
        current = self._match_index + 1 if self._matches else 0
        total = len(self._matches)
        mode = ''
        if total and self._search_mode == 'text':
            mode = ' 文本' if self.language == 'zh' else ' text'
        elif total and self._search_mode == 'tree':
            mode = ' 树' if self.language == 'zh' else ' tree'
        self.search_status.setText(f'{current} / {total}{mode}')

    def _move_match(self, delta: int):
        if not self._matches:
            if self.search_edit.text().strip():
                self._search(self.search_edit.text())
            return
        if self._search_mode == 'tree':
            old_idx = self._matches[self._match_index]
            old_item = self._items.get(old_idx)
            if old_item is not None:
                paint_tree_item(old_item, matched=True)
                self._painted_indices.add(old_idx)
        self._match_index = (self._match_index + delta) % len(self._matches)
        self._focus_match(take_focus=True)
        self._update_search_status()

    def _prev_match(self):
        self._move_match(-1)

    def _next_match(self):
        self._move_match(1)

    def _focus_match(self, *, take_focus: bool = True):
        if not self._matches or self._match_index < 0:
            return
        if self._search_mode == 'text':
            apply_text_match_index(self.text_edit, self._text_spans, self._match_index, take_focus=take_focus)
        else:
            idx = self._matches[self._match_index]
            item = self._focus_node(idx)
            if item is not None:
                paint_tree_item(item, matched=True, current=True)
                self._painted_indices.add(idx)
                self._locate_text(item)

    # —— 辅助方法 ——

    @staticmethod
    def _copy_text(text: str | None):
        if text is not None:
            QApplication.clipboard().setText(str(text))

    @staticmethod
    def _stats(text: str) -> str:
        if not text:
            return '0 行 / 0 字'
        lines = text.count('\n') + (0 if text.endswith('\n') else 1)
        chars = len(text)
        size = f'{chars / 1000:.1f}k' if chars >= 10000 else str(chars)
        return f'{lines} 行 / {size} 字'

    def _repolish_status(self):
        style = self.status_label.style()
        if style is not None:
            style.unpolish(self.status_label)
            style.polish(self.status_label)
        self.status_label.update()

    def set_zoom_group(self, group: FontZoomGroup | None) -> None:
        self._zoom.set_group(group)
