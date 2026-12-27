# -*- coding: utf-8 -*-
"""可编辑桌面悬浮工具栏。

收起态：品牌 floating Logo（无 P/× 文字）。
展开态：用户配置的 1–6 个快捷入口 + 底部「打开完整工作台」。
"""

from __future__ import annotations

from PyQt6.QtCore import QAbstractAnimation, QEvent, QPoint, QRect, QSize, Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QAction, QCursor, QIcon
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ui.design_system import apply_button
from ui.table_utils import autofit_columns
from ui.chat_kit import ChatView, Composer
from ui.field_metrics import size_line
from ui.thinking_indicator import ThinkingIndicator
from ui.brand_wait_ring import BrandWaitRing
from ui.icons import apply_icon, brand_pixmap, icon_pixmap, qicon
from ui.navigation_model import (
    DEFAULT_FLOATING_SHORTCUTS,
    display_name,
    display_tooltip,
    icon_role_for,
    normalize_floating_shortcuts,
)


class _QuickChatWorker(QThread):
    completed = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, messages: list[dict], cfg: dict, parent=None):
        super().__init__(parent)
        self.messages = list(messages)
        self.cfg = dict(cfg)
        self.cancelled = False

    def run(self):
        try:
            from tools.intranet_llm import chat_completions, scrub_chat_messages
            text = chat_completions(scrub_chat_messages(self.messages), cfg=self.cfg)
            if self.cancelled:
                return
            self.completed.emit(text)
        except Exception as exc:
            if self.cancelled:
                return
            self.failed.emit(str(exc))


class QuickPanel(QWidget):
    """桌面悬浮工具栏；圆形品牌按钮是展开与收起状态唯一且不变的屏幕锚点。"""

    COMPACT_SIZE = (52, 52)
    BUTTON_SIZE = 44
    BUTTON_MARGIN = 4
    # 快捷工具 / 随手记 / AI 对话统一展开尺寸，切换标签页面不跳动、顶栏与胶囊不裁切
    PANEL_WIDTH = 392
    PANEL_HEIGHT = 432
    LEARN_PANEL_WIDTH = 392
    HEADER_HEIGHT = 40
    FOOTER_HEIGHT = 38
    CARD_HEIGHT = 58
    GRID_GAP = 8
    PANEL_PAD = 12
    LEARN_SEARCH_HEIGHT = 520
    CHAT_PANEL_WIDTH = 392
    CHAT_PANEL_HEIGHT = 432
    JOT_PANEL_WIDTH = 392
    JOT_PANEL_HEIGHT = 432

    @staticmethod
    def _tool_flags(*, always_on_top: bool = True) -> Qt.WindowType:
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        return flags

    def __init__(self, main_window, language='zh'):
        # 不把主窗口设为 owner。Windows 上带 owner 的 Tool 窗口会随主窗口
        # 一起显示、隐藏和最小化，无法单独停留在桌面上操作。
        super().__init__(None)
        self._main_window = main_window
        self.language = language
        self.expanded = False
        self._mode = 'tools'  # 'tools' | 'chat'
        self._chat_worker: _QuickChatWorker | None = None
        self._chat_messages: list[dict] = []
        self._drag_offset = None
        self._dragging = False
        self._compact_position = QPoint()
        # 贴边收起：靠边时只露 PEEK 像素，鼠标移上滑出
        self._tucked = False
        self._tuck_timer = QTimer(self)
        self._tuck_timer.setSingleShot(True)
        self._tuck_timer.setInterval(900)
        self._tuck_timer.timeout.connect(self._tuck)
        self._slide = None
        self._shortcuts = list(DEFAULT_FLOATING_SHORTCUTS)
        self._private_unlocked = False
        self._expand_right = False
        self.tool_buttons: list[QPushButton] = []
        self.setWindowFlags(self._tool_flags(always_on_top=True))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self._setup_ui()
        self.set_language(language)
        self._place_initially()

    # ── 生命周期 / 配置 ──────────────────────────────────────────

    def _setup_ui(self):
        # 外框和开关按钮使用固定几何位置，不参与动态布局，避免 Windows
        # 在下一帧重新布局后造成屏幕锚点漂移。
        self.shell = QFrame(self)
        self.shell.setObjectName('floating-toolbar')

        self.toggle_btn = QPushButton(self)
        self.toggle_btn.setObjectName('floating-toggle')
        self.toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.toggle_btn.clicked.connect(self._on_toggle_clicked)
        self._apply_toggle_icon()

        self.compact_wait_ring = BrandWaitRing(self.toggle_btn)
        self.compact_wait_ring.move(6, 6)

        self.tools = QWidget(self)
        self.tools.setObjectName('floating-tools')
        tools_layout = QVBoxLayout(self.tools)
        tools_layout.setContentsMargins(self.PANEL_PAD, self.PANEL_PAD, self.PANEL_PAD, self.PANEL_PAD)
        tools_layout.setSpacing(8)

        # 顶部：Logo + 模式切换（快捷工具 / 随手记 / AI 对话） + 编辑 + 收起
        self.header_bar = QWidget()
        self.header_bar.setFixedHeight(self.HEADER_HEIGHT)
        header = QHBoxLayout(self.header_bar)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(5)
        self.header_logo = QLabel()
        self.header_logo.setFixedSize(22, 22)
        self.header_logo.setObjectName('floating-header-logo')
        header.addWidget(self.header_logo)

        from PyQt6.QtWidgets import QSizePolicy
        for attr, text, mode_key, checked in (
            ('mode_tools_btn', '快捷工具', 'tools', True),
            ('mode_jot_btn', '随手记', 'jot', False),
            ('mode_chat_btn', 'AI 对话', 'chat', False),
        ):
            btn = QPushButton(text)
            btn.setObjectName('floating-mode-btn')
            btn.setCheckable(True)
            btn.setChecked(checked)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _c=False, m=mode_key: self._set_mode(m))
            setattr(self, attr, btn)
            header.addWidget(btn)

        self.title = self.mode_tools_btn  # 兼容引用

        header.addStretch(1)
        self.edit_btn = QPushButton()
        self.edit_btn.setObjectName('floating-icon-btn')
        self.edit_btn.setFixedSize(28, 28)
        self.edit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.edit_btn.setToolTip('编辑快捷入口')
        self.edit_btn.clicked.connect(self.open_editor)
        apply_icon(self.edit_btn, 'edit', size=16)
        header.addWidget(self.edit_btn)
        self.collapse_btn = QPushButton()
        self.collapse_btn.setObjectName('floating-icon-btn')
        self.collapse_btn.setFixedSize(28, 28)
        self.collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_btn.setToolTip('收起')
        self.collapse_btn.clicked.connect(self.hide_panel)
        apply_icon(self.collapse_btn, 'close', size=16)
        header.addWidget(self.collapse_btn)
        tools_layout.addWidget(self.header_bar)

        # 剪贴板闪电感知条（检测到 MyBatis 日志 / 堆栈 / 压缩 JSON / 时间戳时自动浮现）
        self.clip_smart_bar = QFrame()
        self.clip_smart_bar.setObjectName('floating-clip-smart-bar')
        self.clip_smart_bar.setStyleSheet(
            'QFrame#floating-clip-smart-bar {'
            ' background: #F3EFFE; border: 1px solid #D8CEF6; border-radius: 8px;'
            '}'
            'QLabel#floating-clip-smart-lbl { color: #3D2E7C; font-size: 12px; font-weight: 600; background: transparent; }'
        )
        clip_row = QHBoxLayout(self.clip_smart_bar)
        clip_row.setContentsMargins(8, 5, 8, 5)
        clip_row.setSpacing(6)
        self.clip_smart_label = QLabel()
        self.clip_smart_label.setObjectName('floating-clip-smart-lbl')
        clip_row.addWidget(self.clip_smart_label, 1)
        self.clip_smart_action_btn = QPushButton()
        apply_button(self.clip_smart_action_btn, 'primary', compact=True)
        self.clip_smart_action_btn.setFixedHeight(24)
        self.clip_smart_action_btn.clicked.connect(self._execute_clipboard_intent)
        clip_row.addWidget(self.clip_smart_action_btn)
        self.clip_smart_open_btn = QPushButton()
        apply_button(self.clip_smart_open_btn, 'ghost', compact=True)
        self.clip_smart_open_btn.setFixedHeight(24)
        self.clip_smart_open_btn.clicked.connect(self._open_clipboard_intent_in_main)
        clip_row.addWidget(self.clip_smart_open_btn)
        self.clip_smart_bar.hide()
        self._detected_clip_intent: dict | None = None
        self._detected_clip_raw: str = ''
        tools_layout.addWidget(self.clip_smart_bar)

        # 中间：两列卡片网格
        self.grid_host = QWidget()
        self.grid_host.setObjectName('floating-grid')
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 4, 0, 4)
        self.grid.setHorizontalSpacing(self.GRID_GAP)
        self.grid.setVerticalSpacing(self.GRID_GAP)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, 1)
        tools_layout.addWidget(self.grid_host, 1)

        self.preview = QWidget()
        self.preview.setObjectName('floating-preview')
        preview_l = QVBoxLayout(self.preview)
        preview_l.setContentsMargins(0, 0, 0, 0)
        preview_l.setSpacing(6)
        preview_head = QHBoxLayout()
        self.preview_back = QPushButton()
        self.preview_back.setObjectName('floating-icon-btn')
        self.preview_back.setFixedHeight(28)
        self.preview_back.clicked.connect(self._hide_result_preview)
        preview_head.addWidget(self.preview_back)
        self.preview_title = QLabel()
        self.preview_title.setObjectName('floating-title')
        preview_head.addWidget(self.preview_title, 1)
        self.preview_gen_bundle = QPushButton()
        apply_button(self.preview_gen_bundle, 'primary', compact=True)
        self.preview_gen_bundle.setMinimumWidth(72)
        self.preview_gen_bundle.clicked.connect(lambda: self._generate_from_preview('bundle'))
        preview_head.addWidget(self.preview_gen_bundle)
        self.preview_gen_personal = QPushButton()
        apply_button(self.preview_gen_personal, 'secondary', compact=True)
        self.preview_gen_personal.setMinimumWidth(68)
        self.preview_gen_personal.clicked.connect(lambda: self._generate_from_preview('personal'))
        preview_head.addWidget(self.preview_gen_personal)
        self.preview_gen_unit = QPushButton()
        apply_button(self.preview_gen_unit, 'secondary', compact=True)
        self.preview_gen_unit.setMinimumWidth(68)
        self.preview_gen_unit.clicked.connect(lambda: self._generate_from_preview('unit'))
        preview_head.addWidget(self.preview_gen_unit)
        self.preview_gen_vin = QPushButton()
        apply_button(self.preview_gen_vin, 'secondary', compact=True)
        self.preview_gen_vin.setMinimumWidth(68)
        self.preview_gen_vin.clicked.connect(lambda: self._generate_from_preview('vin'))
        preview_head.addWidget(self.preview_gen_vin)
        preview_l.addLayout(preview_head)
        self.preview_hint = QLabel()
        self.preview_hint.setObjectName('field-hint')
        self.preview_hint.setWordWrap(True)
        preview_l.addWidget(self.preview_hint)
        self.preview_table = QTableWidget(0, 2)
        self.preview_table.setObjectName('floating-preview-table')
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectItems)
        self.preview_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.preview_table.verticalHeader().setVisible(False)
        self.preview_table.verticalHeader().setDefaultSectionSize(28)
        autofit_columns(self.preview_table)
        self.preview_table.setShowGrid(False)
        self.preview_table.itemDoubleClicked.connect(self._copy_preview_item)
        preview_l.addWidget(self.preview_table, 1)
        preview_actions = QHBoxLayout()
        preview_actions.addStretch()
        self.preview_open_full_btn = QPushButton()
        apply_button(self.preview_open_full_btn, 'ghost', compact=True)
        self.preview_open_full_btn.clicked.connect(
            lambda: self._open_main_page(int(getattr(self, '_preview_index', 1) or 1))
        )
        preview_actions.addWidget(self.preview_open_full_btn)
        preview_l.addLayout(preview_actions)
        self.preview.hide()
        tools_layout.addWidget(self.preview, 1)

        self.learn_search = QWidget()
        self.learn_search.setObjectName('floating-learn-search')
        learn_l = QVBoxLayout(self.learn_search)
        learn_l.setContentsMargins(0, 0, 0, 0)
        learn_l.setSpacing(6)
        learn_head = QHBoxLayout()
        self.learn_back = QPushButton()
        self.learn_back.setObjectName('floating-icon-btn')
        self.learn_back.setFixedHeight(28)
        self.learn_back.clicked.connect(self._hide_learning_search)
        learn_head.addWidget(self.learn_back)
        self.learn_title = QLabel()
        self.learn_title.setObjectName('floating-title')
        learn_head.addWidget(self.learn_title, 1)
        self.learn_count = QLabel()
        self.learn_count.setObjectName('small-label')
        learn_head.addWidget(self.learn_count)
        learn_l.addLayout(learn_head)
        self.learn_search_edit = QLineEdit()
        self.learn_search_edit.setObjectName('ops-search')
        self.learn_search_edit.setClearButtonEnabled(True)
        size_line(self.learn_search_edit, 'search')
        self.learn_search_edit.textChanged.connect(self._on_learning_search_changed)
        learn_l.addWidget(self.learn_search_edit)
        self._learn_search_debounce = QTimer(self)
        self._learn_search_debounce.setSingleShot(True)
        self._learn_search_debounce.setInterval(220)
        self._learn_search_debounce.timeout.connect(self._run_learning_search)
        self.learn_hint = QLabel()
        self.learn_hint.setObjectName('field-hint')
        self.learn_hint.setWordWrap(True)
        learn_l.addWidget(self.learn_hint)
        self.learn_list = QListWidget()
        self.learn_list.setObjectName('floating-learn-list')
        self.learn_list.setUniformItemSizes(False)
        self.learn_list.currentItemChanged.connect(self._show_learning_entry)
        self.learn_list.itemDoubleClicked.connect(self._copy_learning_entry)
        learn_l.addWidget(self.learn_list, 1)
        self.learn_content = QPlainTextEdit()
        self.learn_content.setObjectName('floating-learn-content')
        self.learn_content.setReadOnly(True)
        learn_l.addWidget(self.learn_content, 1)
        learn_actions = QHBoxLayout()
        self.learn_open_full_btn = QPushButton()
        apply_button(self.learn_open_full_btn, 'ghost', compact=True)
        self.learn_open_full_btn.clicked.connect(lambda: self._open_main_page(8))
        learn_actions.addWidget(self.learn_open_full_btn)
        learn_actions.addStretch()
        self.learn_copy_btn = QPushButton()
        apply_button(self.learn_copy_btn, 'primary', compact=True)
        self.learn_copy_btn.clicked.connect(self._copy_learning_entry)
        learn_actions.addWidget(self.learn_copy_btn)
        learn_l.addLayout(learn_actions)
        self.learn_search.hide()
        tools_layout.addWidget(self.learn_search, 1)
        self._learn_entries = []
        self._learn_current = None

        # AI 对话容器（纯文本多轮聊天，不 import panels）
        self.chat_container = QWidget()
        self.chat_container.setObjectName('floating-chat')
        chat_l = QVBoxLayout(self.chat_container)
        chat_l.setContentsMargins(0, 4, 0, 4)
        chat_l.setSpacing(6)

        chat_top = QHBoxLayout()
        chat_top.setSpacing(6)
        self.chat_model_combo = QComboBox()
        self.chat_model_combo.setToolTip('选择已启用的模型')
        chat_top.addWidget(self.chat_model_combo, 1)

        self.chat_clear_btn = QPushButton()
        self.chat_clear_btn.setObjectName('floating-icon-btn')
        self.chat_clear_btn.setFixedSize(28, 28)
        self.chat_clear_btn.setToolTip('清空会话')
        apply_icon(self.chat_clear_btn, 'delete', size=16)
        self.chat_clear_btn.clicked.connect(self._clear_chat)
        chat_top.addWidget(self.chat_clear_btn)
        chat_l.addLayout(chat_top)

        self.chat_history = ChatView()
        chat_l.addWidget(self.chat_history, 1)
        self.chat_thinking = ThinkingIndicator(text='正在等待回复…')
        self.chat_thinking.hide()
        chat_l.addWidget(self.chat_thinking)

        self.chat_composer = Composer(compact=True)
        self.chat_input = self.chat_composer.input
        self.chat_composer.send_requested.connect(self._on_chat_send_or_stop)
        self.chat_composer.stop_requested.connect(self._on_chat_send_or_stop)
        chat_l.addWidget(self.chat_composer)

        chat_bottom = QHBoxLayout()
        self.open_full_chat_btn = QPushButton('打开完整模型聊天')
        self.open_full_chat_btn.setObjectName('floating-home')
        self.open_full_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_full_chat_btn.clicked.connect(lambda: self._activate(16))
        chat_bottom.addWidget(self.open_full_chat_btn)
        chat_l.addLayout(chat_bottom)

        self.chat_container.hide()
        tools_layout.addWidget(self.chat_container, 1)

        # 随手记容器（与全局 QuickJotPopup 同源，不 import panels）
        from ui.quick_jot_popup import QuickJotWidget
        self.jot_container = QuickJotWidget(
            close_on_enter=False,
            language=self.language,
            add_note_handler=self._forward_home_action,
            delete_note_handler=self._forward_home_action,
        )
        self.jot_container.open_daily_requested.connect(self._open_daily_from_jot)
        self.jot_container.close_requested.connect(self.hide_panel)
        self.jot_container.hide()
        tools_layout.addWidget(self.jot_container, 1)

        # 底部：打开完整工作台 + 设置快捷入口
        self.footer_bar = QWidget()
        self.footer_bar.setFixedHeight(self.FOOTER_HEIGHT)
        footer = QHBoxLayout(self.footer_bar)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        self.home_btn = QPushButton()
        self.home_btn.setObjectName('floating-home')
        self.home_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.home_btn.clicked.connect(lambda: self._activate(0))
        footer.addWidget(self.home_btn)
        self.ticket_btn = QPushButton()
        self.ticket_btn.setObjectName('floating-home')
        self.ticket_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ticket_btn.clicked.connect(self._open_ticket_submit)
        footer.addWidget(self.ticket_btn)
        self.footer_edit_btn = QPushButton()
        self.footer_edit_btn.setObjectName('floating-home')
        self.footer_edit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.footer_edit_btn.clicked.connect(self.open_editor)
        footer.addWidget(self.footer_edit_btn)
        tools_layout.addWidget(self.footer_bar)

        for widget in (self.toggle_btn, self.title, self.shell, self.header_logo):
            widget.installEventFilter(self)
        for widget in (self, self.toggle_btn, self.shell, self.title, self.tools):
            widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            widget.customContextMenuRequested.connect(
                lambda position, source=widget: self._show_context_menu(source.mapToGlobal(position))
            )
        self._rebuild_cards()
        self._apply_compact_geometry()
        self._refresh_header_logo()

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        self.mode_tools_btn.setText('快捷工具' if zh else 'Tools')
        self.mode_jot_btn.setText('随手记' if zh else 'Quick Jot')
        self.mode_chat_btn.setText('AI 对话' if zh else 'AI Chat')
        if hasattr(self, 'jot_container'):
            self.jot_container.set_language(language)
        self.home_btn.setText('工作台' if zh else 'Home')
        self.home_btn.setToolTip('打开完整工作台' if zh else 'Open workspace')
        self.ticket_btn.setText('一键提签' if zh else 'Ticket')
        self.footer_edit_btn.setText('快捷入口' if zh else 'Edit')
        self.footer_edit_btn.setToolTip('设置快捷入口' if zh else 'Edit shortcuts')
        self.open_full_chat_btn.setText('打开完整模型聊天' if zh else 'Open Full Model Chat')
        self.chat_composer.set_language(language)
        self.chat_clear_btn.setToolTip('清空会话' if zh else 'Clear chat')
        self._sync_chat_running_state(self._chat_worker is not None)
        self._refresh_ticket_button()
        self.edit_btn.setToolTip('编辑快捷入口' if zh else 'Edit shortcuts')
        self.collapse_btn.setToolTip('收起' if zh else 'Collapse')
        self.toggle_btn.setToolTip('打开快捷工具' if zh else 'Open quick tools')
        self.preview_back.setText('返回' if zh else 'Back')
        self.preview_gen_bundle.setText('人+车套包' if zh else 'Bundle')
        self.preview_gen_bundle.setToolTip(
            '一键生成同省份「姓名+身份证+手机+车牌+VIN+发动机号+银行卡+信用代码」并复制'
            if zh else 'Generate & copy coherent Person + Vehicle + Company test bundle'
        )
        self.preview_gen_personal.setText('个人' if zh else 'Personal')
        self.preview_gen_unit.setText('单位' if zh else 'Company')
        self.preview_gen_vin.setText('换一批' if zh else 'Generate')
        if hasattr(self, 'clip_smart_open_btn'):
            self.clip_smart_open_btn.setText('打开' if zh else 'Open')
        self.preview_open_full_btn.setText('打开完整页' if zh else 'Open Full Page')
        self.preview_table.setToolTip('双击单元格复制该字段' if zh else 'Double-click a cell to copy that field')
        self.learn_back.setText('返回' if zh else 'Back')
        self.learn_title.setText('自我学习' if zh else 'Learning')
        self.learn_search_edit.setPlaceholderText(
            '全文搜索：标题、正文、标签、来源……' if zh else
            'Search title, content, tags and source…'
        )
        self.learn_open_full_btn.setText('打开完整页' if zh else 'Open Full Page')
        self.learn_copy_btn.setText('复制内容' if zh else 'Copy')
        self.learn_list.setToolTip('单击查看，双击复制内容' if zh else 'Click to view, double-click to copy')
        if self.learn_search.isVisible():
            self._run_learning_search()
        self._rebuild_cards()
        if self.preview.isVisible() and getattr(self, '_preview_index', None) is not None:
            self._fill_result_preview(self._preview_index)

    def _forward_home_action(self, payload: dict) -> dict:
        handler = getattr(self._main_window, '_handle_home_action', None)
        if callable(handler):
            return handler(payload)
        from tools import home_actions
        return home_actions.handle(payload)

    def _activate_main_window(self) -> None:
        restore = getattr(self._main_window, 'restore_and_activate', None)
        if callable(restore):
            restore()
            return
        from ui.prism_window_frame import restore_window_preserving_state
        restore_window_preserving_state(self._main_window)

    def _open_daily_from_jot(self, date_str: str = '') -> None:
        opener = getattr(self._main_window, '_open_daily_report', None)
        if callable(opener):
            self._activate_main_window()
            opener(date_str)
            self.hide_panel()
            return
        self._open_main_page(9)

    def refresh_jot(self) -> None:
        if hasattr(self, 'jot_container') and not self.jot_container.isHidden():
            self.jot_container.refresh_context()

    def open_jot_mode(self) -> None:
        self.show_panel()
        self._set_mode('jot')

    def _set_mode(self, mode: str):
        self._mode = mode
        is_tools = (mode == 'tools')
        is_jot = (mode == 'jot')
        is_chat = (mode == 'chat')
        self.footer_bar.setVisible(is_tools)
        self.mode_tools_btn.setChecked(is_tools)
        self.mode_jot_btn.setChecked(is_jot)
        self.mode_chat_btn.setChecked(is_chat)
        self.edit_btn.setVisible(is_tools)
        if is_tools:
            self.chat_container.hide()
            self.jot_container.hide()
            self.grid_host.show()
            self.home_btn.show()
            self.ticket_btn.show()
            self.footer_edit_btn.show()
            self._refresh_clipboard_smart_bar()
        elif is_jot:
            self.clip_smart_bar.hide()
            self.grid_host.hide()
            self.preview.hide()
            self.learn_search.hide()
            self.chat_container.hide()
            self.home_btn.hide()
            self.ticket_btn.hide()
            self.footer_edit_btn.hide()
            self.jot_container.refresh_context()
            self.jot_container.show()
            self.jot_container.focus_input()
        else:
            self.clip_smart_bar.hide()
            self.grid_host.hide()
            self.preview.hide()
            self.learn_search.hide()
            self.jot_container.hide()
            self.home_btn.hide()
            self.ticket_btn.hide()
            self.footer_edit_btn.hide()
            self._reload_chat_models()
            self.chat_container.show()
            self.chat_input.setFocus()
        if self.expanded:
            self._layout_expanded()

    def _reload_chat_models(self):
        try:
            from tools.intranet_llm import list_enabled_items
            items = list_enabled_items()
        except Exception:
            items = []
        self.chat_model_combo.blockSignals(True)
        self.chat_model_combo.clear()
        for it in items:
            self.chat_model_combo.addItem(f"{it.get('name') or ''} ({it.get('model') or ''})", it)
        if not items:
            self.chat_model_combo.addItem('未配置可用模型', None)
        self.chat_model_combo.blockSignals(False)

    def _clear_chat(self):
        self._stop_chat()
        self._chat_messages.clear()
        self.chat_history.clear()

    def _stop_chat(self):
        if self._chat_worker is not None:
            self._chat_worker.cancelled = True
            self._chat_worker = None
        self._sync_chat_running_state(False)

    def _on_chat_send_or_stop(self):
        if self._chat_worker is not None:
            self._stop_chat()
            self._append_chat_message('system', '已停止' if self.language == 'zh' else 'Stopped')
            return
        text = self.chat_input.toPlainText().strip()
        if not text:
            return
        model_cfg = self.chat_model_combo.currentData()
        if not model_cfg or not isinstance(model_cfg, dict):
            self._append_chat_message('system', '未选择或未配置启用的内网模型，请前往设置中配置。')
            return
        self.chat_input.clear()
        self._chat_messages.append({'role': 'user', 'content': text})
        self._append_chat_message('user', text)
        self._sync_chat_running_state(True)
        self._chat_worker = _QuickChatWorker(self._chat_messages, model_cfg, self)
        self._chat_worker.completed.connect(self._on_chat_completed)
        self._chat_worker.failed.connect(self._on_chat_failed)
        self._chat_worker.finished.connect(self._chat_worker.deleteLater)
        self._chat_worker.start()

    def _on_chat_completed(self, answer: str):
        if self.sender() is not self._chat_worker:
            return
        self._chat_worker = None
        self._sync_chat_running_state(False)
        self._chat_messages.append({'role': 'assistant', 'content': answer})
        self._append_chat_message('assistant', answer)

    def _on_chat_failed(self, error: str):
        if self.sender() is not self._chat_worker:
            return
        self._chat_worker = None
        self._sync_chat_running_state(False)
        self._append_chat_message('system', f'模型返回异常：{error}')

    def _sync_chat_running_state(self, running: bool):
        zh = self.language == 'zh'
        self.compact_wait_ring.set_running(running)
        self.chat_thinking.set_text('正在等待回复…' if zh else 'Waiting for reply…')
        if running:
            self.chat_thinking.start()
        else:
            self.chat_thinking.stop()
            self.chat_thinking.hide()
        self.chat_composer.set_running(running)

    def _append_chat_message(self, role: str, content: str):
        zh = self.language == 'zh'
        if role == 'user':
            prefix = '👤 ' + ('我' if zh else 'Me')
        elif role == 'assistant':
            prefix = '🤖 ' + ('模型' if zh else 'Assistant')
        else:
            prefix = 'ℹ️ ' + ('系统' if zh else 'System')
        self.chat_history.append_message({'role': role, 'label': prefix, 'content': content})

    def apply_shortcuts(self, shortcuts, *, private_unlocked: bool | None = None):
        """刷新快捷配置；保留面板位置与展开/收起状态。"""
        if private_unlocked is not None:
            self._private_unlocked = bool(private_unlocked)
        self._shortcuts = normalize_floating_shortcuts(
            shortcuts, private_unlocked=self._private_unlocked
        )
        was_expanded = self.expanded
        self._rebuild_cards()
        if hasattr(self, 'ticket_btn'):
            self._refresh_ticket_button()
        if was_expanded:
            self._layout_expanded()
        else:
            self._apply_compact_geometry()

    def set_private_unlocked(self, unlocked: bool):
        self._private_unlocked = bool(unlocked)
        self._shortcuts = normalize_floating_shortcuts(
            self._shortcuts, private_unlocked=self._private_unlocked
        )
        self._rebuild_cards()
        if hasattr(self, 'ticket_btn'):
            self._refresh_ticket_button()
        if self.expanded:
            self._layout_expanded()

    def current_shortcuts(self) -> list[int]:
        return list(self._shortcuts)

    # ── 卡片网格 ────────────────────────────────────────────────

    def _rebuild_cards(self):
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()  # 先隐藏：deleteLater 前不再以默认尺寸闪现
                widget.deleteLater()
        self.tool_buttons = []
        for position, index in enumerate(self._shortcuts):
            button = QPushButton()
            button.setObjectName('floating-item')
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(self.CARD_HEIGHT)
            name = display_name(index, self.language)
            button.setText(name)
            button.setToolTip(display_tooltip(index, self.language) or name)
            apply_icon(button, icon_role_for(index), size=20)
            button.clicked.connect(lambda checked=False, value=index: self._activate(value))
            row, col = divmod(position, 2)
            self.grid.addWidget(button, row, col)
            self.tool_buttons.append(button)

    def _content_height(self) -> int:
        if hasattr(self, 'learn_search') and not self.learn_search.isHidden():
            return self.LEARN_SEARCH_HEIGHT
        if hasattr(self, 'preview') and not self.preview.isHidden():
            return self.PANEL_HEIGHT
        if self._mode == 'jot' or (hasattr(self, 'jot_container') and not self.jot_container.isHidden()):
            return self.JOT_PANEL_HEIGHT
        if self._mode == 'chat' or (hasattr(self, 'chat_container') and not self.chat_container.isHidden()):
            return self.CHAT_PANEL_HEIGHT
        return self.PANEL_HEIGHT

    def _expanded_size(self) -> tuple[int, int]:
        if hasattr(self, 'learn_search') and not self.learn_search.isHidden():
            return self.LEARN_PANEL_WIDTH + 16, self.LEARN_SEARCH_HEIGHT + 16
        return self.PANEL_WIDTH + 16, self._content_height() + 16

    # ── 品牌图标 ────────────────────────────────────────────────

    def _theme_tint(self) -> str:
        try:
            from ui.theme_manager import ThemeManager
            return ThemeManager.instance().token('PRIMARY_ACTIVE')
        except Exception:
            return '#6C58D9'

    def _surface_tint(self) -> str:
        try:
            from ui.theme_manager import ThemeManager
            return ThemeManager.instance().token('TEXT_STRONG')
        except Exception:
            return '#262438'

    def _apply_toggle_icon(self):
        # 收起态是棱镜紫色悬浮球，Logo 用纯白高对比棱镜折叠 P + 星标
        tint = self._surface_tint() if self.expanded else '#FFFFFF'
        icon_size = 22 if self.expanded else 26
        pix = brand_pixmap('floating', size=icon_size, tint=tint)
        if pix.isNull():
            # 最后回退：app ico 缩放，仍不使用文字 P
            pix = brand_pixmap('app_ico', size=icon_size, tint=tint)
        if not pix.isNull():
            self.toggle_btn.setIcon(QIcon(pix))
            self.toggle_btn.setIconSize(QSize(icon_size, icon_size))
            self.toggle_btn.setText('')
        else:
            self.toggle_btn.setText('')

    def _refresh_header_logo(self):
        pix = brand_pixmap('floating', size=22, tint=self._theme_tint())
        if not pix.isNull():
            self.header_logo.setPixmap(pix)

    def refresh_brand_icons(self):
        """主题切换后刷新收起/头部 Logo 染色。"""
        self._apply_toggle_icon()
        self._refresh_header_logo()
        apply_icon(self.edit_btn, 'edit', size=16)
        apply_icon(self.collapse_btn, 'close', size=16)
        self._rebuild_cards()

    # ── 几何 ────────────────────────────────────────────────────

    def _clamp_to_available(self, pos: QPoint, width: int, height: int) -> QPoint:
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
        x = max(area.left(), min(int(pos.x()), area.right() - width + 1))
        y = max(area.top(), min(int(pos.y()), area.bottom() - height + 1))
        return QPoint(x, y)

    def _place_initially(self):
        self._tuck_timer.stop()
        if self._slide is not None:
            self._slide.stop()
        self._tucked = False
        primary = QApplication.primaryScreen()
        screen = primary.availableGeometry() if primary else QRect(0, 0, 1920, 1080)
        width, height = self.COMPACT_SIZE
        x = screen.right() - width - 18
        y = screen.center().y() - height // 2
        self._compact_position = self._clamp_to_available(QPoint(x, y), width, height)
        self.setGeometry(self._compact_position.x(), self._compact_position.y(), width, height)
        self._apply_compact_geometry()

    def reset_position(self):
        was_visible = self.isVisible()
        if self.expanded:
            self.toggle_expanded()
        self._place_initially()
        if was_visible:
            self.show()
            self.raise_()

    def apply_preferences(self, opacity=96, always_on_top=True):
        was_visible = self.isVisible()
        position = QPoint(self.pos())
        desired = self._tool_flags(always_on_top=bool(always_on_top))
        current = self.windowFlags()
        on_top = bool(current & Qt.WindowType.WindowStaysOnTopHint)
        is_tool = bool(current & Qt.WindowType.Tool)
        if on_top != bool(always_on_top) or not is_tool:
            self.setWindowFlags(desired)
            self.move(position)
            if was_visible:
                self.show()
                self.raise_()
        self.set_opacity(opacity)

    # 收起态时鼠标不在上面就半透明，少挡内容；移上去恢复
    IDLE_OPACITY_FACTOR = 0.6

    def _effective_opacity(self) -> float:
        base = getattr(self, '_preferred_opacity', 0.96)
        if not self.expanded and not self.underMouse():
            return max(0.35, base * self.IDLE_OPACITY_FACTOR)
        return base

    def enterEvent(self, event):  # noqa: N802
        super().enterEvent(event)
        self._untuck()
        self.setWindowOpacity(self._effective_opacity())

    def leaveEvent(self, event):  # noqa: N802
        super().leaveEvent(event)
        if self._slide is not None and self._slide.state() == QAbstractAnimation.State.Running:
            return
        self.setWindowOpacity(self._effective_opacity())
        self._schedule_tuck()

    def set_opacity(self, opacity):
        self._preferred_opacity = max(0.45, min(1.0, float(opacity) / 100.0))
        opacity_value = self._effective_opacity()
        self.setWindowOpacity(opacity_value)
        if self.isVisible():
            QTimer.singleShot(0, lambda value=opacity_value: self.setWindowOpacity(value))

    def _apply_compact_geometry(self):
        width, height = self.COMPACT_SIZE
        self.shell.setGeometry(0, 0, width, height)
        self.toggle_btn.setGeometry(
            self.BUTTON_MARGIN, self.BUTTON_MARGIN,
            self.BUTTON_SIZE, self.BUTTON_SIZE,
        )
        self.tools.hide()
        self.shell.setProperty('compact', True)
        self.shell.style().unpolish(self.shell)
        self.shell.style().polish(self.shell)
        self._apply_toggle_icon()
        self.setWindowOpacity(self._effective_opacity())

    def _apply_expanded_geometry(self):
        width, height = self._expanded_size()
        self.shell.setGeometry(8, 8, width - 16, height - 16)
        # 收起 Logo 锚点：向左展开时在右侧；向右展开时在左侧
        if self._expand_right:
            toggle_x = self.BUTTON_MARGIN + 8
        else:
            toggle_x = width - self.BUTTON_SIZE - self.BUTTON_MARGIN - 8
        self.toggle_btn.setGeometry(
            toggle_x,
            self.BUTTON_MARGIN + 8,
            self.BUTTON_SIZE,
            self.BUTTON_SIZE,
        )
        # 实际面板内容在 shell 内，tools 覆盖主体（对齐 300px/360px/340px，避免二次 shadow inset）
        self.tools.setGeometry(8, 8, width - 16, height - 16)
        self.tools.show()
        self.tools.raise_()
        self.toggle_btn.raise_()
        self.shell.setProperty('compact', False)
        self.shell.style().unpolish(self.shell)
        self.shell.style().polish(self.shell)
        self._apply_toggle_icon()
        # 展开时 toggle 叠在右上/左上角外，内容区自带 collapse 按钮
        self.toggle_btn.hide()
        self.setWindowOpacity(self._effective_opacity())

    def _layout_expanded(self):
        """根据 compact 锚点计算展开矩形，避免越界。"""
        width, height = self._expanded_size()
        anchor = QPoint(self._compact_position)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        area = screen.availableGeometry()

        # 优先向左展开（锚点在右侧）
        left = anchor.x() - (width - self.COMPACT_SIZE[0])
        self._expand_right = False
        if left < area.left():
            left = anchor.x()
            self._expand_right = True
        if left + width > area.right() + 1:
            left = max(area.left(), area.right() - width + 1)

        top = anchor.y()
        if top + height > area.bottom() + 1:
            top = max(area.top(), area.bottom() - height + 1)
        if top < area.top():
            top = area.top()

        self.setGeometry(left, top, width, height)
        self._apply_expanded_geometry()

    def _button_global_top_left(self):
        if self.toggle_btn.isVisible():
            return self.toggle_btn.mapToGlobal(QPoint(0, 0))
        # 展开时 toggle 隐藏：用 compact 锚点
        return self._compact_position + QPoint(self.BUTTON_MARGIN, self.BUTTON_MARGIN)

    # ── 贴边收起 ────────────────────────────────────────────────

    EDGE_SNAP = 8
    PEEK = 14

    def _screen_area(self) -> QRect:
        center = self._compact_position + QPoint(self.COMPACT_SIZE[0] // 2, self.COMPACT_SIZE[1] // 2)
        screen = QApplication.screenAt(center) or QApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)

    def _dock_side(self) -> str:
        """收起态的停靠边：仅当用户拖到紧贴屏幕左右边缘（<= EDGE_SNAP）时才启用贴边收起。"""
        if self.expanded:
            return ''
        area = self._screen_area()
        width = self.COMPACT_SIZE[0]
        if self._compact_position.x() + width >= area.right() - self.EDGE_SNAP:
            return 'right'
        if self._compact_position.x() <= area.left() + self.EDGE_SNAP:
            return 'left'
        return ''

    def _tucked_x(self, side: str, area: QRect) -> int:
        width = self.COMPACT_SIZE[0]
        return area.right() - self.PEEK + 1 if side == 'right' else area.left() - width + self.PEEK

    def _cursor_in_dock_zone(self) -> bool:
        """判断鼠标是否仍处于展开球与贴边球的联合热区内，防止滑入鼠标下方引发反复横跳。"""
        side = self._dock_side()
        if not side:
            return False
        area = self._screen_area()
        w, h = self.COMPACT_SIZE
        untucked_rect = QRect(self._compact_position, QSize(w, h))
        tucked_rect = QRect(QPoint(self._tucked_x(side, area), self._compact_position.y()), QSize(w, h))
        zone = untucked_rect.united(tucked_rect).adjusted(-8, -8, 8, 8)
        try:
            return zone.contains(QCursor.pos())
        except Exception:
            return False

    def _snap_to_edge(self) -> None:
        """拖到边缘附近时贴齐边缘。"""
        side = self._dock_side()
        area = self._screen_area()
        width = self.COMPACT_SIZE[0]
        if side == 'right':
            self._compact_position.setX(area.right() - width + 1)
        elif side == 'left':
            self._compact_position.setX(area.left())

    def _slide_to(self, target: QPoint) -> None:
        from PyQt6.QtCore import QEasingCurve, QPropertyAnimation
        if self._slide is not None:
            self._slide.stop()
        if not self.isVisible() or not getattr(self, '_motion_ok', lambda: True)():
            self.move(target)
            return
        if self.pos() == target:
            return
        self._slide = QPropertyAnimation(self, b'pos', self)
        self._slide.setDuration(160)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._slide.setStartValue(self.pos())
        self._slide.setEndValue(target)
        self._slide.finished.connect(self._on_slide_finished)
        self._slide.start()

    def _on_slide_finished(self) -> None:
        self.setWindowOpacity(self._effective_opacity())
        if not self._tucked and not self.expanded and not self._dragging:
            if not self.underMouse() and not self._cursor_in_dock_zone():
                self._schedule_tuck()

    def _tuck(self) -> None:
        side = self._dock_side()
        if not side or self.expanded or self._dragging:
            return
        if self.underMouse() or self._cursor_in_dock_zone():
            # 鼠标仍在边缘停靠热区：延后再检，绝不主动滑到光标底下造成移入/移出死循环
            self._tuck_timer.start()
            return
        area = self._screen_area()
        x = self._tucked_x(side, area)
        self._tucked = True
        self._slide_to(QPoint(x, self._compact_position.y()))

    def _untuck(self) -> None:
        self._tuck_timer.stop()
        if not self._tucked:
            return
        self._tucked = False
        self._slide_to(QPoint(self._compact_position))

    def _schedule_tuck(self) -> None:
        if not self.expanded and self._dock_side():
            self._tuck_timer.start()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._schedule_tuck()

    # ── 展开/收起 ───────────────────────────────────────────────

    def _on_toggle_clicked(self):
        if self._dragging:
            return
        self.toggle_expanded()

    def toggle_expanded(self):
        if not self.expanded:
            self._tuck_timer.stop()
            if self._slide is not None:
                self._slide.stop()
            if not self._tucked:
                self._compact_position = QPoint(self.pos())
            self._tucked = False
            self.expanded = True
            if self._mode == 'tools':
                self._refresh_clipboard_smart_bar()
            self._layout_expanded()
        else:
            self._hide_result_preview()
            self._hide_learning_search(relayout=False)
            self.expanded = False
            width, height = self.COMPACT_SIZE
            self.setGeometry(
                self._compact_position.x(), self._compact_position.y(), width, height,
            )
            self.toggle_btn.show()
            self._apply_compact_geometry()
            self._schedule_tuck()

    def show_panel(self):
        if self.parentWidget() is not None:
            self.setParent(None)
        if not self.expanded:
            self.toggle_expanded()
        elif self._mode == 'tools':
            self._refresh_clipboard_smart_bar()
            self._layout_expanded()
        self.show()
        self.raise_()
        self.activateWindow()

    def _refresh_clipboard_smart_bar(self):
        if not hasattr(self, 'clip_smart_bar'):
            return
        if self._mode != 'tools' or self.preview.isVisible() or self.learn_search.isVisible():
            self.clip_smart_bar.hide()
            return
        try:
            from tools.text_dev_helpers import CLIPBOARD_SCAN_MAX_CHARS, detect_clipboard_intent
            cb = QApplication.clipboard()
            raw = cb.text() if cb is not None else ''
            # 读入即限制最大扫描长度，杜绝超大剪贴板阻塞
            sample = raw[:CLIPBOARD_SCAN_MAX_CHARS + 1] if raw else ''
            intent = detect_clipboard_intent(sample)
        except Exception:
            intent = None
            sample = ''
        if not intent:
            self._detected_clip_intent = None
            self._detected_clip_raw = ''
            self.clip_smart_bar.hide()
            return
        zh = self.language == 'zh'
        self._detected_clip_intent = intent
        self._detected_clip_raw = sample[:CLIPBOARD_SCAN_MAX_CHARS]
        label = intent.get('label_zh') if zh else intent.get('label_en')
        act = intent.get('action_zh') if zh else intent.get('action_en')
        self.clip_smart_label.setText(f'⚡ {label}')
        self.clip_smart_action_btn.setText(str(act or ('一键处理' if zh else 'Convert')))
        self.clip_smart_open_btn.setText('打开' if zh else 'Open')
        self.clip_smart_bar.show()

    def _execute_clipboard_intent(self):
        intent = self._detected_clip_intent
        if not intent or not self._detected_clip_raw:
            return
        zh = self.language == 'zh'
        try:
            from tools.text_dev_helpers import apply_clipboard_intent
            converted = apply_clipboard_intent(self._detected_clip_raw, str(intent.get('kind') or ''))
            if converted:
                QApplication.clipboard().setText(converted)
                self.clip_smart_label.setText('✓ 已转换并复制到剪贴板' if zh else '✓ Converted & copied')
        except Exception as exc:
            self.clip_smart_label.setText(f'转换失败：{str(exc)[:24]}')

    def _open_clipboard_intent_in_main(self):
        intent = self._detected_clip_intent or {}
        raw = self._detected_clip_raw
        target = str(intent.get('target_tab') or '')
        self._open_main_page(11)
        ensure = getattr(self._main_window, '_ensure_format_panel', None)
        panel = ensure() if callable(ensure) else getattr(self._main_window, 'format_panel', None)
        if panel is None or not raw:
            return
        if target == 'mybatis' and hasattr(panel, 'open_mybatis'):
            panel.open_mybatis(raw)
        elif target == 'json' and hasattr(panel, 'open_json'):
            try:
                from tools.text_dev_helpers import apply_clipboard_intent
                panel.open_json(apply_clipboard_intent(raw, 'json'))
            except Exception:
                panel.open_json(raw)
        elif target in ('java_stack', 'timestamp', 'url') and hasattr(panel, 'open_text_helper'):
            panel.open_text_helper(raw, mode_key=target)

    def _refresh_ticket_button(self):
        try:
            from tools.ticket_submit import configured_ticket_profiles
            visible = bool(configured_ticket_profiles())
        except Exception:
            visible = False
        self.ticket_btn.setVisible(visible)
        self.ticket_btn.setToolTip(
            '一键提签（无需打开主窗口）' if self.language == 'zh' else 'Submit upgrade ticket'
        )

    def _open_ticket_submit(self):
        opener = getattr(self._main_window, 'open_ticket_submit', None)
        if callable(opener):
            opener(compact=True)
            return
        show_info = getattr(self._main_window, 'statusBar', None)
        if callable(show_info):
            return

    def hide_panel(self):
        if self.preview.isVisible():
            self._hide_result_preview()
        if self.learn_search.isVisible():
            self._hide_learning_search()
        if self.expanded:
            self.toggle_expanded()

    def open_editor(self):
        settings = {}
        private_unlocked = self._private_unlocked
        if hasattr(self._main_window, '_settings'):
            settings = dict(self._main_window._settings)
        if hasattr(self._main_window, '_private_unlocked'):
            private_unlocked = bool(self._main_window._private_unlocked)
        settings['floating_shortcuts'] = list(self._shortcuts)

        def _on_saved(saved):
            if hasattr(self._main_window, '_apply_settings'):
                self._main_window._apply_settings(saved)
            else:
                self.apply_shortcuts(
                    saved.get('floating_shortcuts'),
                    private_unlocked=private_unlocked,
                )
            if hasattr(self._main_window, 'settings_panel'):
                try:
                    self._main_window.settings_panel.load_values(saved)
                except Exception:
                    pass

        from ui.floating_shortcuts_editor import open_floating_shortcuts_editor
        open_floating_shortcuts_editor(
            self,
            settings,
            language=self.language,
            private_unlocked=private_unlocked,
            on_saved=_on_saved,
        )

    def _open_main_page(self, index: int):
        self._activate_main_window()
        self._main_window.navigate_to(int(index))
        self.hide_panel()

    def _activate(self, index):
        if index in (1, 4):
            self._open_result_preview(index)
            return
        if index == 8:
            self._open_learning_search()
            return
        self._open_main_page(index)

    def _open_result_preview(self, index: int):
        if not self.expanded:
            self.toggle_expanded()
        self._preview_index = index
        if index == 1 and getattr(self, '_preview_credit_side', None) is None:
            self._preview_credit_side = 'personal'
        self._hide_learning_search(relayout=False)
        self.clip_smart_bar.hide()
        self.grid_host.hide()
        self.preview.show()
        self._fill_result_preview(index)
        self._layout_expanded()

    def _hide_result_preview(self):
        self.preview.hide()
        if not self.learn_search.isVisible():
            self.grid_host.show()
            self._refresh_clipboard_smart_bar()
        self._preview_index = None
        if self.expanded:
            self._layout_expanded()

    def _open_learning_search(self):
        if not self.expanded:
            self.toggle_expanded()
        self.preview.hide()
        self.grid_host.hide()
        self.learn_search.show()
        self._learn_entries = self._load_learning_entries()
        self._run_learning_search()
        self._layout_expanded()
        self.learn_search_edit.setFocus()
        self.learn_search_edit.selectAll()

    def _hide_learning_search(self, *, relayout=True):
        if hasattr(self, '_learn_search_debounce'):
            self._learn_search_debounce.stop()
        self.learn_search.hide()
        if not self.preview.isVisible():
            self.grid_host.show()
        if relayout and self.expanded:
            self._layout_expanded()

    def _load_learning_entries(self) -> list:
        win = self._main_window
        panel = getattr(win, 'personal_panel', None)
        tab = getattr(panel, 'knowledge_tab', None) if panel is not None else None
        if tab is not None and hasattr(tab, 'all_entries'):
            try:
                return list(tab.all_entries() or [])
            except Exception:
                pass
        from tools.personal_knowledge import collect_knowledge_entries, rebuild_search_index
        entries = collect_knowledge_entries()
        rebuild_search_index(entries)
        return entries

    def _on_learning_search_changed(self, _text):
        self._learn_search_debounce.start()

    def _run_learning_search(self):
        from tools.personal_knowledge import search_entries
        zh = self.language == 'zh'
        query = (self.learn_search_edit.text() or '').strip()
        hits = search_entries(self._learn_entries, query)
        self.learn_count.setText(f'{len(hits)} 条' if zh else f'{len(hits)}')
        if not self._learn_entries:
            self.learn_hint.setText(
                '还没有学习资料。打开完整工作台后可粘贴或导入。' if zh else
                'No notes yet. Open the workspace to paste or import.'
            )
        elif not hits:
            self.learn_hint.setText('没有匹配内容' if zh else 'No matching notes')
        else:
            self.learn_hint.setText(
                '单击查看，双击或点「复制内容」复制。' if zh else
                'Click to view. Double-click or Copy to copy.'
            )
        current_id = self._learn_current.get('id') if self._learn_current else None
        self.learn_list.blockSignals(True)
        self.learn_list.clear()
        selected = None
        for entry in hits:
            item = QListWidgetItem(self._learning_item_label(entry))
            item.setData(Qt.ItemDataRole.UserRole, entry)
            item.setSizeHint(QSize(0, 42))
            tooltip = self._learning_entry_text(entry, limit=800)
            if tooltip:
                item.setToolTip(tooltip)
            self.learn_list.addItem(item)
            if current_id and entry.get('id') == current_id:
                selected = item
        if selected is None and self.learn_list.count():
            selected = self.learn_list.item(0)
        self.learn_list.blockSignals(False)
        if selected is not None:
            self.learn_list.setCurrentItem(selected)
        else:
            self._show_learning_entry(None)

    @staticmethod
    def _learning_item_label(entry: dict) -> str:
        from tools.list_pin import decorate_title, is_pinned
        from tools.personal_knowledge import CATEGORIES
        raw_title = entry.get('title') or '未命名'
        title = decorate_title(raw_title, is_pinned(entry))
        category = CATEGORIES.get(entry.get('category'), CATEGORIES['other'])
        source = '已更新' if entry.get('builtin_source') else ('内置' if entry.get('builtin') else '我的')
        file_type = entry.get('file_type') or (
            'EXCEL' if entry.get('content_type') == 'workbook_sheet' else 'TXT'
        )
        pin_tag = ' · 置顶' if is_pinned(entry) else ''
        return f'{title}\n{file_type} · {category} · {source}{pin_tag}'

    @staticmethod
    def _learning_entry_text(entry: dict | None, *, limit: int | None = None) -> str:
        if not entry:
            return ''
        if entry.get('content_type') == 'workbook_sheet':
            from tools.personal_knowledge import workbook_display_value, workbook_header_row_index, workbook_sensitive_columns
            columns = workbook_sensitive_columns(entry)
            header = workbook_header_row_index(entry)
            lines = []
            size = 0
            for index, row in enumerate(entry.get('rows') or []):
                line = '\t'.join(
                    workbook_display_value('' if cell is None else str(cell), col, columns, header=index == header)
                    for col, cell in enumerate(row or [])
                )
                lines.append(line)
                size += len(line) + 1
                if limit is not None and size > limit:
                    break
            return '\n'.join(lines)[:limit]
        return str(entry.get('content') or '')[:limit]

    def _show_learning_entry(self, current, _previous=None):
        entry = current.data(Qt.ItemDataRole.UserRole) if current else None
        self._learn_current = entry if isinstance(entry, dict) else None
        text = self._learning_entry_text(self._learn_current)
        self.learn_content.setPlainText(text)
        self.learn_copy_btn.setEnabled(bool(text.strip()))

    def _copy_learning_entry(self, *_args):
        cursor = self.learn_content.textCursor()
        selected = cursor.selectedText().replace('\u2029', '\n').strip()
        text = selected or (self.learn_content.toPlainText() or '').strip()
        if text:
            QApplication.clipboard().setText(text)

    def _fill_result_preview(self, index: int):
        zh = self.language == 'zh'
        win = self._main_window
        self.preview_gen_bundle.setVisible(index in (1, 4))
        self.preview_gen_personal.setVisible(index == 1)
        self.preview_gen_unit.setVisible(index == 1)
        self.preview_gen_vin.setVisible(index == 4)
        side = getattr(self, '_preview_credit_side', None) or 'personal'
        if side == 'bundle' and getattr(self, '_last_test_bundle', None):
            from tools.test_bundle import bundle_preview_rows
            self.preview_title.setText('人+车测试套包' if zh else 'Test Bundle')
            headers = ('要素项', '测试值（双击单拷）') if zh else ('Field', 'Value')
            rows = [list(pair) for pair in bundle_preview_rows(self._last_test_bundle, language=self.language)]
            self.preview_table.clear()
            self.preview_table.setColumnCount(2)
            self.preview_table.setHorizontalHeaderLabels(headers)
            self.preview_hint.setText(
                '✓ 整套要素已复制到剪贴板；双击任意行可单独复制该字段值。'
                if zh else '✓ Full bundle copied; double-click any row to copy single value.'
            )
            self.preview_table.setRowCount(len(rows))
            for r_idx, (label_text, val_text) in enumerate(rows):
                lbl_item = QTableWidgetItem(label_text)
                lbl_item.setData(Qt.ItemDataRole.UserRole, {'copy_value': val_text})
                val_item = QTableWidgetItem(val_text)
                val_item.setData(Qt.ItemDataRole.UserRole, {'copy_value': val_text})
                val_item.setToolTip(('双击复制：' if zh else 'Double-click to copy: ') + val_text)
                self.preview_table.setItem(r_idx, 0, lbl_item)
                self.preview_table.setItem(r_idx, 1, val_item)
                self.preview_table.setRowHeight(r_idx, 28)
            return
        if index == 1:
            self.preview_title.setText('证件类型' if zh else 'Documents')
            ensure = getattr(win, '_ensure_credit_panel', None)
            if callable(ensure):
                try:
                    ensure()
                except Exception:
                    pass
            panel = getattr(win, 'credit_panel', None)
            headers = ('名称', '证件号码') if zh else ('Name', 'Number')
            side = getattr(self, '_preview_credit_side', None) or 'personal'
            if panel is not None:
                personal = list(getattr(panel, '_personal_results', None) or [])
                unit = list(getattr(panel, '_unit_results', None) or [])
                if side == 'personal' and not personal and unit:
                    side = 'unit'
                if side == 'unit' and not unit and personal:
                    side = 'personal'
                self._preview_credit_side = side
            rows = self._credit_preview_rows(panel, side)
        else:
            self.preview_title.setText('车辆 VIN' if zh else 'VIN')
            ensure = getattr(win, '_ensure_vin_panel', None)
            if callable(ensure):
                try:
                    ensure()
                except Exception:
                    pass
            panel = getattr(win, 'vin_panel', None)
            headers = ('车牌号', 'VIN', '发动机号') if zh else ('Plate', 'VIN', 'Engine')
            rows = self._vin_preview_rows(panel)
        self.preview_table.clear()
        self.preview_table.setColumnCount(len(headers))
        self.preview_table.setHorizontalHeaderLabels(headers)
        if not rows:
            self.preview_hint.setText(
                '点右上角生成。双击单元格复制该字段。' if zh else
                'Use Generate. Double-click a cell to copy that field.'
            )
            self.preview_table.setRowCount(0)
            return
        self.preview_hint.setText('双击单元格复制该字段' if zh else 'Double-click a cell to copy that field')
        self.preview_table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(('双击复制：' if zh else 'Double-click to copy: ') + value)
                self.preview_table.setItem(row, column, item)
                self.preview_table.setRowHeight(row, 28)

    @staticmethod
    def _credit_preview_rows(panel, side: str = 'personal') -> list[list[str]]:
        rows = []
        if panel is None:
            return rows
        source = (
            getattr(panel, '_unit_results', None)
            if side == 'unit' else getattr(panel, '_personal_results', None)
        )
        for record in list(source or []):
            rows.append([
                str(record.get('name') or ''),
                str(record.get('document') or ''),
            ])
        return rows

    @staticmethod
    def _vin_preview_rows(panel) -> list[list[str]]:
        rows = []
        if panel is None:
            return rows
        for record in list(getattr(panel, '_results', None) or []):
            rows.append([
                str(record.get('plate') or ''),
                str(record.get('vin') or ''),
                str(record.get('engine_no') or ''),
            ])
        return rows

    def _generate_from_preview(self, kind: str):
        if kind == 'bundle':
            from tools.test_bundle import format_test_bundle_text, generate_test_bundle
            bundle = generate_test_bundle(include_unit=True, include_bank_card=True)
            self._last_test_bundle = bundle
            self._preview_credit_side = 'bundle'
            QApplication.clipboard().setText(
                format_test_bundle_text(bundle, include_unit=True, include_bank_card=True, language=self.language)
            )
            target_idx = getattr(self, '_preview_index', None) or 1
            self._preview_index = target_idx
            self._fill_result_preview(target_idx)
            return
        win = self._main_window
        count = 10
        if kind in ('personal', 'unit'):
            ensure = getattr(win, '_ensure_credit_panel', None)
            if callable(ensure):
                ensure()
            panel = getattr(win, 'credit_panel', None)
            if panel is None:
                return
            if kind == 'personal':
                from tools.id_documents import generate_personal_records
                doc_kind = 'resident_id'
                if hasattr(panel, 'personal_type') and panel.personal_type.currentData():
                    doc_kind = panel.personal_type.currentData()
                if hasattr(panel, 'personal_qty'):
                    try:
                        count = max(1, min(200, int(panel.personal_qty.value())))
                    except Exception:
                        count = 10
                panel._personal_results = generate_personal_records(doc_kind, count)
            else:
                from tools.credit_code import generate_unit_records
                if hasattr(panel, 'unit_qty'):
                    try:
                        count = max(1, min(200, int(panel.unit_qty.value())))
                    except Exception:
                        count = 10
                panel._unit_results = generate_unit_records(count)
            self._preview_credit_side = kind
            if hasattr(panel, 'isVisible') and panel.isVisible() and hasattr(panel, '_update_table'):
                if hasattr(panel, 'category_tabs'):
                    panel.category_tabs.setCurrentIndex(0 if kind == 'personal' else 1)
                panel._update_table()
            self._preview_index = 1
            self._fill_result_preview(1)
            return
        ensure = getattr(win, '_ensure_vin_panel', None)
        if callable(ensure):
            ensure()
        panel = getattr(win, 'vin_panel', None)
        if panel is None:
            return
        from tools.vin_generator import generate_vehicle_batch
        if hasattr(panel, 'qty'):
            try:
                count = max(1, min(200, int(panel.qty.value())))
            except Exception:
                count = 10
        year = 2026
        if hasattr(panel, 'year_combo') and panel.year_combo.currentText():
            try:
                year = int(panel.year_combo.currentText())
            except Exception:
                year = 2026
        panel._results = generate_vehicle_batch(count, year)
        if hasattr(panel, 'isVisible') and panel.isVisible() and hasattr(panel, '_generate'):
            # 主界面已打开时同步表格
            try:
                panel._generate()
            except Exception:
                pass
        self._preview_index = 4
        self._preview_credit_side = 'vin'
        self._fill_result_preview(4)

    def _copy_preview_item(self, item):
        payload = item.data(Qt.ItemDataRole.UserRole) or {}
        navigate = payload.get('navigate')
        if navigate is not None:
            self._activate_main_window()
            self._main_window.navigate_to(int(navigate))
            return
        explicit_val = str(payload.get('copy_value') or '').strip()
        text = explicit_val or (item.text() or '').strip()
        if text:
            QApplication.clipboard().setText(text)
            if hasattr(self, 'preview_hint') and self.preview.isVisible():
                short = text if len(text) <= 24 else (text[:23] + '…')
                self.preview_hint.setText(
                    f'✓ 已复制：{short}' if self.language == 'zh' else f'✓ Copied: {short}'
                )

    def _quick_copy_test_bundle(self):
        from tools.test_bundle import format_test_bundle_text, generate_test_bundle
        bundle = generate_test_bundle(include_unit=True, include_bank_card=True)
        self._last_test_bundle = bundle
        self._preview_credit_side = 'bundle'
        QApplication.clipboard().setText(
            format_test_bundle_text(bundle, include_unit=True, include_bank_card=True, language=self.language)
        )
        self._open_result_preview(1)

    def _show_context_menu(self, global_position):
        menu = QMenu()
        zh = self.language == 'zh'
        jot_action = QAction('随手记（记录今日工作）' if zh else 'Quick Jot (Log Today)', menu)
        jot_action.triggered.connect(self.open_jot_mode)
        menu.addAction(jot_action)
        bundle_action = QAction('⚡ 一键复制：人+车全套测试包' if zh else '⚡ Copy Person+Vehicle Test Bundle', menu)
        bundle_action.triggered.connect(self._quick_copy_test_bundle)
        menu.addAction(bundle_action)
        edit_action = QAction('编辑快捷入口' if zh else 'Edit shortcuts', menu)
        edit_action.triggered.connect(self.open_editor)
        menu.addAction(edit_action)
        close_action = QAction('关闭悬浮栏' if zh else 'Close floating toolbar', menu)
        close_action.triggered.connect(self.close_toolbar)
        menu.addAction(close_action)
        menu.exec(global_position)

    def close_toolbar(self):
        self._stop_chat()
        if self.expanded:
            self.expanded = False
            width, height = self.COMPACT_SIZE
            self.setGeometry(
                self._compact_position.x(), self._compact_position.y(), width, height,
            )
            self.toggle_btn.show()
            self._apply_compact_geometry()
        self.hide()

    def shutdown(self):
        self.close_toolbar()
        self.close()
        self.deleteLater()

    def eventFilter(self, watched, event):
        if watched in (self.toggle_btn, self.title, self.shell, self.header_logo):
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self._dragging = False
            elif event.type() == QEvent.Type.MouseMove and self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
                target = event.globalPosition().toPoint() - self._drag_offset
                if (target - self.pos()).manhattanLength() > 3:
                    self._dragging = True
                    screen = QApplication.screenAt(event.globalPosition().toPoint()) or QApplication.primaryScreen()
                    area = screen.availableGeometry()
                    target.setX(max(area.left(), min(target.x(), area.right() - self.width() + 1)))
                    target.setY(max(area.top(), min(target.y(), area.bottom() - self.height() + 1)))
                    self.move(target)
                    return True
            elif event.type() == QEvent.Type.MouseButtonRelease and self._drag_offset is not None:
                self._drag_offset = None
                if self._dragging:
                    if self.expanded:
                        # 展开拖动后：把 compact 锚点对齐到当前右上/左上
                        if self._expand_right:
                            self._compact_position = QPoint(self.pos().x(), self.pos().y())
                        else:
                            self._compact_position = QPoint(
                                self.pos().x() + self.width() - self.COMPACT_SIZE[0],
                                self.pos().y(),
                            )
                    else:
                        button_position = self._button_global_top_left()
                        self._compact_position = button_position - QPoint(self.BUTTON_MARGIN, self.BUTTON_MARGIN)
                        # 拖到屏幕边缘附近：贴齐边缘，移开后自动缩成一条窄边
                        self._snap_to_edge()
                        self.move(self._compact_position)
                        self._schedule_tuck()
                    self._dragging = False
                    return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.hide_panel()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        # 点击面板外：若主窗也未持有焦点则收起（Tool 窗体较特殊，保留 Esc）
        super().focusOutEvent(event)
