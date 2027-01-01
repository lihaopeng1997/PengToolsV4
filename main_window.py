# -*- coding: utf-8 -*-
import datetime
import importlib
import json
import math
import os
import time

from PyQt6.QtCore import QPoint, QEvent, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QBoxLayout, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QMainWindow, QMenu,
    QInputDialog, QLineEdit, QPushButton, QScrollArea, QSizePolicy,
    QStackedWidget, QStatusBar, QToolButton, QVBoxLayout, QWidget,
)

# 业务面板按需 import/构造（见 _ensure_*），避免启动时一次加载全部模块
from ui.confirm_dialog import ask_close_action
from ui.field_metrics import size_combo
from ui.icons import NAV_ICON_BY_INDEX, apply_icon, brand_pixmap, qicon
from ui.navigation_model import (
    GROUP_LABELS, NAV_MODEL, SQL_CONSOLE_NAV, AI_PARENT_NAV, AI_CHAT_NAV, AI_WORKBENCH_NAV,
    SQL_DB_NAV_START, SQL_DB_NAV_MAX, FIXED_DB_PAGES, CODE_MERGE_NAV,
    canonical_nav_index, dialect_for_nav, display_name, icon_role_for, is_parent_nav,
    nav_is_db_slot, resolve_db_slot_index,
)
from ui import web_shell as _web_shell
WEB_SHELL_AVAILABLE = _web_shell.WEB_SHELL_AVAILABLE
from ui.layout_metrics import STATUS_H
from ui.module_tabs import ModuleTabs
from ui.prism_title_bar import PrismTitleBar
from ui.prism_window_frame import PrismWindowFrame, set_window_topmost_no_flicker
from ui.web_diagnostics import log_web_event
from ui.responsive import LayoutModeController, NAV_ICON, content_margin_for_mode, is_icon_nav, nav_width_for_mode
from config import (
    APP_BUILD_DATE, APP_NAME, APP_VERSION_LABEL, app_version_text,
    load_settings, normalize_settings, save_settings,
)

# stack index → 属性名（与 _stack_index_for_nav 一致）
# 0–12 历史内置面板；13=模型聊天；14=Agent 工作台；15–46=旧数据库槽位；47=统一数据中心
_BUILTIN_ATTRS = (
    'dashboard_panel', 'credit_panel', 'sql_panel', 'docx_panel',
    'vin_panel', 'gateway_panel', 'ops_panel', 'settings_panel',
    'personal_panel', 'requirement_panel', 'format_panel',
    'interface_debug_panel', 'ops_log_panel', 'model_chat_panel',
    'agent_workbench_panel',
)
DB_ATTRS = tuple(f'db_panel_{i}' for i in range(32))
_DATA_CENTER_ATTR = 'data_center_panel'
_CODE_MERGE_ATTR = 'code_merge_panel'
_STACK_PANEL_ATTRS = _BUILTIN_ATTRS + DB_ATTRS + (_DATA_CENTER_ATTR, _CODE_MERGE_ATTR)
STACK_DB_START = 15  # stack index 15 → nav 18 (SQL_DB_NAV_START) Oracle 面板
STACK_DATA_CENTER = len(_BUILTIN_ATTRS) + len(DB_ATTRS)
STACK_CODE_MERGE = STACK_DATA_CENTER + 1



def _user_initials(name) -> str:
    """顶栏头像字：中文取第一个字，英文取前两个字母（大写）。"""
    text = ''.join(str(name or '').split()) or 'Lihp'
    if any('一' <= ch <= '鿿' for ch in text):
        return next(ch for ch in text if '一' <= ch <= '鿿')
    letters = [ch for ch in text if ch.isalnum()]
    return (''.join(letters[:2]) or text[:2]).upper()

class MainWindow(QMainWindow):
    layout_mode_changed = pyqtSignal(str, bool)

    def __init__(self):
        super().__init__()
        self._settings = load_settings()
        self.language = self._settings['default_language']
        self.hotkey_service = None
        self.tray_service = None
        self.keep_awake_service = None
        self.quick_panel = None
        self._force_exit = False
        self._shutting_down = False
        self._manual_shutdown_pending = False
        self._manual_shutdown_done = False
        self._manual_shutdown_timer_scheduled = False
        self._manual_shutdown_stage = ''
        self._manual_shutdown_action = ''
        self._manual_shutdown_baseline = None
        self._manual_shutdown_gate_active = False
        self._manual_gated_panels = []
        self._manual_shutdown_error = ''
        self._workbench_shutdown_pending = False
        self._workbench_shutdown_done = False
        self._workbench_shutdown_timer_scheduled = False
        self._workbench_shutdown_error = ''
        self._agent_shutdown_pending = False
        self._agent_cleanup_done = False
        self._checking_agent_exit = False
        self._approved_agent_discards = frozenset()
        self._agent_shutdown_timer_scheduled = False
        self._shutdown_finalized = False
        self._agent_shutdown_error = ''
        self._startup_ready = False
        self._announcement_checked = False
        self._boot_step = 0
        self._startup_started_at = time.perf_counter()
        self._startup_interactive_at = None
        self._startup_warmup_started_at = None
        self._startup_paused_for_exit = False
        self._startup_warmup_done = 0
        self._startup_warmup_total = 0
        self._startup_failures = 0
        self._startup_waiting_web_shell = False
        self._startup_panel_timings = {}
        self._startup_metrics = {}
        self._user_navigated = False
        # 从 data/settings.json 恢复彩蛋解锁（升级替换程序文件不丢）
        self._private_unlocked = bool(self._settings.get('private_unlocked', False))
        self._current_nav_index = 0
        self._layout_mode = 'standard'
        self._nav_icon_only = False
        self._nav_collapsed = bool(self._settings.get('sidebar_collapsed', False))
        self._nav_force_expanded = False
        # Pin is a temporary window flag.  It is intentionally not part of
        # settings.json and never changes the floating-toolbar preference.
        self._window_pinned = False
        self.setWindowTitle(APP_NAME)  # V2：标题不再带版本/版本文案
        self.setMinimumSize(960, 640)
        self.resize(1440, 900)
        self._center_on_screen()
        self._layout_controller = LayoutModeController(self)
        self._layout_controller.layout_mode_changed.connect(self._on_layout_mode)
        # 面板槽位先占位，仅工作台即时创建 → 主窗口可立刻 show
        for attr in _STACK_PANEL_ATTRS:
            setattr(self, attr, None)
        self._setup_ui_shell()
        self._egg_clicks = 0
        self._completed_tasks = 0
        self.version_label.installEventFilter(self)
        self.clock_label.installEventFilter(self)
        self.user_chip.installEventFilter(self)
        self._setup_clock()
        language_index = 0 if self.language == 'zh' else 1
        self._language_index = language_index
        self._apply_nav_texts()
        self._apply_density_preferences(self._settings, apply_startup_sidebar=True)
        # 先建工作台，用户立刻看到首页骨架
        self._ensure_dashboard_panel()
        self.stack.setCurrentIndex(0)
        self._refresh_context_header()
        log_web_event(
            'renderers_initialized',
            main_shell=self.main_shell_renderer,
            dashboard=self.dashboard_renderer,
        )
        self._startup_all_done = False
        self._startup_veil = None
        # 测试/offscreen：同步 boot，避免用例拿到半成品窗口
        if os.environ.get('QT_QPA_PLATFORM') == 'offscreen' or os.environ.get('PENGTOOLS_SYNC_BOOT') == '1':
            self._complete_startup_sync()
        else:
            from ui.startup_veil import StartupVeil
            self._startup_veil = StartupVeil(self, language=self.language)
            self._startup_veil.begin(
                '正在初始化界面与工作台…' if self.language == 'zh' else 'Initializing workspace…',
                progress=8.0,
            )
            QTimer.singleShot(0, self._startup_tick)

    def _center_on_screen(self):
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.center() - self.rect().center())

    def _make_stack_host(self):
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        return host, layout

    def _setup_ui_shell(self):
        """仅壳：侧栏 + Stack 占位 + 状态栏。重面板延后构造。"""
        central = QWidget()
        central.setObjectName('prism-client-root')
        central.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self._prism_title_bar = PrismTitleBar(APP_NAME, language=self.language, parent=central)
        self.title_bar = self._prism_title_bar
        self._prism_title_bar.pin_toggled.connect(self._set_window_pinned)
        self._prism_title_bar.minimize_requested.connect(self.showMinimized)
        self._prism_title_bar.maximize_requested.connect(self._toggle_window_maximize)
        self._prism_title_bar.close_requested.connect(self.close)
        self._prism_title_bar.drag_double_clicked.connect(self._toggle_window_maximize)
        self._shell_menus = {}
        root_layout.addWidget(self._prism_title_bar, 0)

        shell_body = QWidget(central)
        shell_body.setObjectName('prism-shell-body')
        layout = QHBoxLayout(shell_body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        root_layout.addWidget(shell_body, 1)

        # Apply the approved client-area frame before the window is shown.
        # The helper only owns native hit testing; closeEvent remains on this
        # MainWindow and keeps the existing confirmation/tray lifecycle.
        self._window_frame = PrismWindowFrame(
            self,
            self._prism_title_bar,
            minimum_size=QSize(960, 640),
        )
        self._window_frame.set_frameless(True)
        self._rebuild_shell_menus()
        self._create_shell_host_controls()
        # ── V2 Web 铬层：可用且未禁用时启用（侧栏双页栈：0=原生保底 1=Web）──
        ui_web_setting = bool(self._settings.get('ui_web_shell', True))
        runtime_web_available = _web_shell.runtime_web_shell_available()
        self._web_shell_enabled = (
            runtime_web_available
            and ui_web_setting
        )
        chrome_local_path = _web_shell.webui_url('vue/chrome.html').toLocalFile()
        dashboard_local_path = _web_shell.webui_url('vue/dashboard.html').toLocalFile()
        log_web_event(
            'startup_web_diagnostics',
            web_shell_available=_web_shell.WEB_SHELL_AVAILABLE,
            import_error=getattr(_web_shell, 'WEB_SHELL_IMPORT_ERROR', ''),
            runtime_available=runtime_web_available,
            ui_web_shell_setting=ui_web_setting,
            web_shell_enabled=self._web_shell_enabled,
            chrome_resolved_path=chrome_local_path,
            chrome_exists=os.path.exists(chrome_local_path),
            dashboard_resolved_path=dashboard_local_path,
            dashboard_exists=os.path.exists(dashboard_local_path),
        )
        self._chrome_bridge = None
        self._dash_web = None
        self._sidebar_stack = None
        self._web_health = _web_shell.WebHealthTracker(expected=('chrome', 'dashboard'), parent=self)
        self._web_timeout_timer = QTimer(self)
        self._web_timeout_timer.setSingleShot(True)
        self._web_timeout_timer.timeout.connect(self._on_web_shell_timeout)
        self._web_shell_ready_announced = False
        if self._web_shell_enabled:
            log_web_event('web_shell_starting', pages='chrome,dashboard')
            self._chrome_bridge = _web_shell.HomeBridge(self)
            self._chrome_bridge.set_nav_model(self._build_web_nav_model())
            self._chrome_bridge.set_username(str(self._settings.get('home_username') or 'Lihp'))
            self._chrome_bridge.navigateRequested.connect(self._show_panel)
            self._chrome_bridge.paletteRequested.connect(self._open_quick_panel)
            # The native popup slot is connected before QWebEngineView is
            # created, so the page bootstrap can observe a truthful capability.
            self._chrome_bridge.navGroupRequested.connect(self._on_web_nav_group_requested)
            self._chrome_bridge.set_summary_provider(self._dashboard_summary_payload)
            self._chrome_bridge.pageReadyReceived.connect(self._on_web_page_ready)
            native_sidebar = self._create_prism_sidebar()
            self._chrome_bridge.set_native_popup_available(True)
            self._chrome_web = _web_shell.create_chrome_widget(self._chrome_bridge)
            self._chrome_web.web_view.loadFinished.connect(
                lambda ok: self._on_web_load_finished('chrome', ok))
            self._chrome_web.web_page.renderProcessTerminated.connect(
                lambda status, code: self._on_web_render_terminated('chrome', status, code))
            side_stack = QStackedWidget()
            side_stack.addWidget(native_sidebar)
            side_stack.addWidget(self._chrome_web)
            side_stack.setCurrentIndex(1)
            self._sidebar_stack = side_stack
            layout.addWidget(side_stack)
            self._web_timeout_timer.start(10000)
        else:
            reason = (
                'ui_web_shell_setting_disabled'
                if not ui_web_setting
                else 'runtime_web_shell_unavailable'
            )
            log_web_event('web_shell_disabled_startup', reason=reason)
            layout.addWidget(self._create_prism_sidebar())

        from ui.page_chrome import FloatingSurfaceHost

        self._workspace_card = QFrame()
        self._workspace_card.setObjectName('workspace-floating-card')
        self._workspace_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._content_layout = QVBoxLayout(self._workspace_card)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(0)

        content = FloatingSurfaceHost(
            self._workspace_card,
            radius=18,
            margins=(2, 12, 12, 12),
        )
        content.setObjectName('content_area')
        self._content_frame = content

        self._context_header = None

        # Tabs identify the current module; keep the workspace directly below them.
        self._module_tabs = ModuleTabs(language=self.language, parent=self._workspace_card)
        self.module_tabs = self._module_tabs
        self._module_tabs.activate_requested.connect(self._on_module_tab_activate)
        self._module_tabs.close_requested.connect(self._on_module_tab_close)
        self._module_tabs.context_requested.connect(self._on_module_tab_context)
        self._content_layout.addWidget(self._module_tabs, 0)

        self._page_body = QFrame(self._workspace_card)
        self._page_body.setObjectName('page-body')
        self._page_body_layout = QVBoxLayout(self._page_body)
        self._page_body_layout.setContentsMargins(16, 12, 16, 14)
        self._page_body_layout.setSpacing(0)

        self.stack = QStackedWidget()
        self.stack.setSizePolicy(
            self.stack.sizePolicy().horizontalPolicy(),
            self.stack.sizePolicy().verticalPolicy(),
        )
        self._panel_hosts = []
        self._panel_host_layouts = []
        for _ in range(len(_STACK_PANEL_ATTRS)):
            host, host_layout = self._make_stack_host()
            self._panel_hosts.append(host)
            self._panel_host_layouts.append(host_layout)
            self.stack.addWidget(host)
        # 兼容旧引用：接口/日志 host
        self._iface_host = self._panel_hosts[11]
        self._iface_host_layout = self._panel_host_layouts[11]
        self._ops_log_host = self._panel_hosts[12]
        self._ops_log_host_layout = self._panel_host_layouts[12]

        # ── V2 Web 首页视图（不挂 Stack，等原生首页 mount 时合成 holder 页）──
        if self._web_shell_enabled:
            self._dash_bridge = _web_shell.HomeBridge(self)
            self._dash_bridge.set_username(str(self._settings.get('home_username') or 'Lihp'))
            self._dash_bridge.set_nav_model(self._build_web_nav_model())
            self._dash_bridge.set_summary_provider(self._dashboard_summary_payload)
            self._dash_bridge.set_home_action_handler(self._handle_home_action)
            self._dash_bridge.pageReadyReceived.connect(self._on_web_page_ready)
            self._dash_bridge.navigateRequested.connect(self._show_panel)
            self._dash_bridge.createRequirementRequested.connect(self._on_web_create_requirement)
            self._dash_bridge.openRequirementRequested.connect(self._on_web_open_requirement)
            self._dash_bridge.openRequirementSectionRequested.connect(self._on_web_open_requirement_section)
            self._dash_web = _web_shell.create_dashboard_widget(self._dash_bridge)
            self._dash_web.web_view.loadFinished.connect(
                lambda ok: self._on_web_load_finished('dashboard', ok))
            self._dash_web.web_page.renderProcessTerminated.connect(
                lambda status, code: self._on_web_render_terminated('dashboard', status, code))
            self._dash_holder = None
            self._sync_web_theme()

        self._page_body_layout.addWidget(self.stack, 1)
        self._content_layout.addWidget(self._page_body, 1)
        layout.addWidget(content, 1)

        self.status_bar = QStatusBar()
        self.status_bar.setObjectName('status_bar')
        self.status_bar.setFixedHeight(STATUS_H)
        self.setStatusBar(self.status_bar)
        self.clock_label = QLabel()
        self.clock_label.setObjectName('clock-label')
        self.status_bar.addPermanentWidget(self.clock_label)
        self.layout_mode_changed.connect(self._broadcast_layout_mode)

        from ui.aurora_progress import AuroraProgress
        self._startup_loading = AuroraProgress(self.centralWidget())
        self._startup_loading.hide()

    def _create_shell_host_controls(self) -> None:
        """Create common shell controls outside the Web/native sidebar stack."""
        controls = QWidget(self._prism_title_bar)
        controls.setObjectName('prism-shell-host-controls')
        controls_layout = QHBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 4, 0)
        controls_layout.setSpacing(4)
        self._shell_controls_layout = controls_layout
        self._sidebar_footer_layout = controls_layout

        self._quick_panel_btn = QPushButton(controls)
        self._quick_panel_btn.setObjectName('context-quick-btn')
        self._quick_panel_btn.setProperty('actionRole', 'ghost')
        self._quick_panel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._quick_panel_btn.setFixedHeight(30)
        apply_icon(self._quick_panel_btn, 'search', size=16)
        self._quick_panel_btn.clicked.connect(self._open_feature_search)
        from PyQt6.QtGui import QKeySequence, QShortcut
        self._feature_search_shortcut = QShortcut(QKeySequence('Ctrl+K'), self)
        self._feature_search_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._feature_search_shortcut.activated.connect(self._open_feature_search)
        controls_layout.addWidget(self._quick_panel_btn)

        self._collapse_btn = QPushButton(controls)
        self._collapse_btn.setObjectName('sidebar-collapse-btn')
        self._collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._collapse_btn.setFixedSize(30, 30)
        apply_icon(self._collapse_btn, 'collapse', size=16)
        self._collapse_btn.clicked.connect(self._toggle_nav_collapse)
        controls_layout.addWidget(self._collapse_btn)
        # 标题栏右侧只保留搜索：收起导航在「视图」菜单
        self._collapse_btn.setProperty('titlebarHidden', True)
        self._collapse_btn.hide()

        self.version_label = QLabel('作者：Lihp', controls)
        self.version_label.setObjectName('sidebar_version')
        # 标题栏不再常驻作者文字；版本信息与解锁入口在头像菜单里
        self.version_label.setProperty('titlebarHidden', True)
        self.version_label.hide()
        self.version_label.setToolTip(
            f'版本：{app_version_text()}\n更新日期：{APP_BUILD_DATE}\n双击解锁私人彩蛋'
        )
        controls_layout.addWidget(self.version_label)

        self.user_chip = QToolButton(controls)
        self.user_chip.setObjectName('user-chip')
        self.user_chip.setText(_user_initials(self._settings.get('home_username')))
        self.user_chip.setToolTip('账户与偏好 · Ctrl+Shift+P 悬浮栏')
        self.user_chip.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.user_chip.setFixedSize(32, 32)
        self._user_menu = QMenu(self)
        self.user_chip.setMenu(self._user_menu)
        controls_layout.addWidget(self.user_chip)
        # 头像菜单的 语言 / 悬浮栏 / 关于 / 解锁 / 退出 已并入 文件·视图·帮助 菜单
        self.user_chip.setProperty('titlebarHidden', True)
        self.user_chip.hide()
        self._prism_title_bar.add_host_widget(controls)

    def _rebuild_shell_menus(self):
        """Attach only existing MainWindow actions to the Prism title bar."""
        if not hasattr(self, '_prism_title_bar'):
            return
        self._shell_maximize_action = None
        zh = self.language == 'zh'
        file_menu = QMenu('文件' if zh else 'File', self)
        new_requirement = file_menu.addAction('新建需求' if zh else 'New requirement')
        new_requirement.triggered.connect(self._on_web_create_requirement)
        daily = file_menu.addAction('日报' if zh else 'Daily report')
        daily.triggered.connect(lambda: self._show_panel(9))
        file_menu.addSeparator()
        close_action = file_menu.addAction('关闭窗口' if zh else 'Close window')
        close_action.triggered.connect(self.close)
        quit_action = file_menu.addAction('退出软件' if zh else 'Exit')
        quit_action.triggered.connect(self.exit_application)

        view_menu = QMenu('视图' if zh else 'View', self)
        collapse = view_menu.addAction('收起导航栏' if zh else 'Collapse navigation')
        collapse.triggered.connect(self._toggle_nav_collapse)
        floating = view_menu.addAction('悬浮工具栏  Ctrl+Shift+P' if zh else 'Floating toolbar  Ctrl+Shift+P')
        floating.triggered.connect(self.toggle_quick_panel)
        lang_menu = view_menu.addMenu('语言' if zh else 'Language')
        lang_menu.addAction('中文').triggered.connect(lambda: self._set_language(0))
        lang_menu.addAction('English').triggered.connect(lambda: self._set_language(1))
        view_menu.addSeparator()
        maximize = view_menu.addAction('还原窗口' if zh else 'Restore window')
        maximize.triggered.connect(self._toggle_window_maximize)
        self._shell_maximize_action = maximize

        help_menu = QMenu('帮助' if zh else 'Help', self)
        guide = help_menu.addAction('使用说明' if zh else 'User guide')
        guide.triggered.connect(self._show_user_guide)
        whats_new = help_menu.addAction('更新公告' if zh else "What's New")
        whats_new.triggered.connect(lambda: self._show_release_announcement(from_startup=False))
        about = help_menu.addAction('关于' if zh else 'About')
        about.triggered.connect(self._show_about)
        unlock = help_menu.addAction('解锁私人工具…' if zh else 'Unlock private tools…')
        unlock.triggered.connect(self._unlock_private_tools)
        help_menu.addSeparator()
        version = help_menu.addAction(f'{APP_NAME} {app_version_text()} · {APP_BUILD_DATE}')
        version.setEnabled(False)
        help_menu.aboutToShow.connect(lambda: unlock.setVisible(not self._private_unlocked))
        self._shell_menus = {
            '文件' if zh else 'File': file_menu,
            '视图' if zh else 'View': view_menu,
            '帮助' if zh else 'Help': help_menu,
        }
        self._prism_title_bar.set_menus(self._shell_menus)
        self._refresh_shell_window_action_text()

    def _refresh_shell_window_action_text(self) -> None:
        action = getattr(self, '_shell_maximize_action', None)
        if action is None:
            return
        zh = self.language == 'zh'
        action.setText(
            ('还原窗口' if zh else 'Restore window')
            if self.isMaximized()
            else ('最大化窗口' if zh else 'Maximize window')
        )

    def _set_window_pinned(self, pinned: bool) -> None:
        """Apply a temporary top-level pin without touching persisted settings."""
        wanted = bool(pinned)
        if wanted == self._window_pinned:
            self._prism_title_bar.set_pinned(wanted)
            return
        self._window_pinned = wanted
        self._prism_title_bar.set_pinned(wanted)
        # Windows 优先走 Win32 SetWindowPos 原地切换 HWND_TOPMOST/HWND_NOTOPMOST，
        # 避免 Qt setWindowFlag 重建原生窗口句柄导致整窗闪一下。
        if set_window_topmost_no_flicker(self, wanted):
            return
        was_visible = self.isVisible()
        state = self.windowState()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, wanted)
        # Qt may hide/recreate the native handle while changing window flags;
        # restore only the state that was already visible to the user.
        if was_visible:
            if state & Qt.WindowState.WindowMaximized:
                self.showMaximized()
            elif state & Qt.WindowState.WindowMinimized:
                self.showMinimized()
            else:
                self.show()

    def _toggle_window_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self._prism_title_bar.set_maximized(self.isMaximized())
        self._refresh_shell_window_action_text()

    def _on_module_tab_activate(self, nav_index: int) -> None:
        self._show_panel(int(nav_index))

    def _on_module_tab_close(self, nav_index: int) -> None:
        """Close only the global navigation entry, preserving its panel cache."""
        index = int(nav_index)
        if index == 0 or index not in self._module_tabs.open_nav_indices:
            return
        # The tab strip is the authoritative visible selection.  _show_panel
        # updates the legacy current index before panel creation, so consult
        # the tab model and restore the old selection if fallback creation
        # fails; otherwise a second close could remove the still-visible tab.
        current_tab = self._module_tabs.current_nav_index
        if index == current_tab:
            fallback = self._module_tabs.neighbor_nav(index)
            old_stack_index = self.stack.currentIndex()
            if not self._show_panel(fallback):
                self._current_nav_index = current_tab
                if self.stack.currentIndex() != old_stack_index:
                    self.stack.setCurrentIndex(old_stack_index)
                self._module_tabs.set_current_nav(current_tab)
                sidebar = getattr(self, '_prism_sidebar', None)
                if sidebar is not None:
                    sidebar.set_current(current_tab)
                return
        self._module_tabs.remove_nav(index)

    def _on_module_tab_context(self, nav_index: int, global_pos) -> None:
        """Right-click menu: close this tab, the others, or every closable tab."""
        tabs = self._module_tabs
        zh = self.language == 'zh'
        menu = QMenu(tabs)
        action_self = menu.addAction('关闭' if zh else 'Close')
        action_others = menu.addAction('关闭其他' if zh else 'Close others')
        action_all = menu.addAction('关闭全部' if zh else 'Close all')
        action_self.setToolTip('关闭此页签' if zh else 'Close this tab')
        action_others.setToolTip('关闭除此页签外的其它页签' if zh else 'Close every tab except this one')
        action_all.setToolTip('关闭全部可关闭页签，首页保留' if zh else 'Close every closable tab; keep Home')
        action_self.setEnabled(bool(tabs.close_targets(nav_index, 'self')))
        action_others.setEnabled(bool(tabs.close_targets(nav_index, 'others')))
        action_all.setEnabled(bool(tabs.close_targets(nav_index, 'all')))
        chosen = menu.exec(global_pos)
        if chosen is action_self:
            scope = 'self'
        elif chosen is action_others:
            scope = 'others'
        elif chosen is action_all:
            scope = 'all'
        else:
            return
        targets = tabs.close_targets(nav_index, scope)
        keep = tabs.keep_nav_after_close(nav_index, scope)
        for index in targets:
            self._on_module_tab_close(index)
        if keep in tabs.open_nav_indices and tabs.current_nav_index != keep:
            self._show_panel(keep)

    def _on_web_nav_group_requested(self, group_key: str, anchor_rect_json: str) -> None:
        """Validate a WebView-local anchor and open the native Prism menu."""
        sidebar = getattr(self, '_prism_sidebar', None)
        chrome = getattr(self, '_chrome_web', None)
        if sidebar is None or chrome is None:
            return
        key = str(group_key or '')
        if len(key) > 128 or not any(
            str(group.get('key', '')) == key
            for group in getattr(sidebar, 'nav_model', {}).get('groups', [])
        ):
            return
        required = ('left', 'top', 'right', 'bottom', 'width', 'height')
        try:
            raw = json.loads(str(anchor_rect_json or ''))
            if not isinstance(raw, dict) or any(field not in raw for field in required):
                return
            values = {field: float(raw[field]) for field in required}
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if not all(math.isfinite(value) for value in values.values()):
            return
        if (
            values['left'] < 0
            or values['top'] < 0
            or values['right'] < values['left']
            or values['bottom'] < values['top']
            or values['width'] < 0
            or values['height'] < 0
        ):
            return
        view = getattr(chrome, 'web_view', None)
        if view is None:
            return
        try:
            origin = view.mapToGlobal(QPoint(0, 0))
        except (RuntimeError, TypeError):
            return
        mapped = {
            'left': origin.x() + values['left'],
            'top': origin.y() + values['top'],
            'right': origin.x() + values['right'],
            'bottom': origin.y() + values['bottom'],
            'width': values['width'],
            'height': values['height'],
        }
        sidebar.show_group_menu_at(key, mapped)

    def _show_startup_loading(self, message: str):
        if not hasattr(self, '_startup_loading') or self._startup_loading is None:
            return
        self._startup_loading.setParent(self.centralWidget())
        self._startup_loading.start_busy(message)
        self._startup_loading.place_overlay(self.centralWidget())
        self._startup_loading.raise_()

    def _hide_startup_loading(self):
        if hasattr(self, '_startup_loading') and self._startup_loading is not None:
            if hasattr(self._startup_loading, 'hide_now'):
                self._startup_loading.hide_now()
                return
            try:
                self._startup_loading._timer.stop()
            except Exception:
                pass
            self._startup_loading.hide()

    def _mount_panel(self, stack_index: int, panel: QWidget):
        """把面板挂到 Stack 固定下标；替换占位 host，使 currentWidget() 即业务面板。"""
        old = self.stack.widget(stack_index)
        was_current = self.stack.currentIndex() == stack_index
        # 先 insert 再 remove，避免 index 漂移
        self.stack.insertWidget(stack_index, panel)
        if old is not None and old is not panel:
            self.stack.removeWidget(old)
            old.setParent(None)
            old.deleteLater()
        # insert 后同 index 可能变成 panel 在 stack_index，再清掉挤到 stack_index+1 的旧件
        # 上面 remove 已处理；再校正 current
        if was_current:
            self.stack.setCurrentIndex(stack_index)
        if stack_index < len(self._panel_hosts):
            self._panel_hosts[stack_index] = panel
        if stack_index == 11:
            self._iface_host = panel
        elif stack_index == 12:
            self._ops_log_host = panel

    def _apply_panel_chrome(self, panel):
        if panel is None:
            return
        if hasattr(panel, 'set_language'):
            try:
                panel.set_language(self.language)
            except Exception:
                pass
        home_text = '返回首页' if self.language == 'zh' else 'Home'
        home_tooltip = '返回首页' if self.language == 'zh' else 'Return to Home'
        for button in panel.findChildren(QPushButton, 'header-home-btn'):
            button.setText(home_text)
            button.setToolTip(home_tooltip)
        if hasattr(panel, 'apply_layout_mode'):
            try:
                panel.apply_layout_mode(self._layout_mode, self._layout_controller.low_height)
            except Exception:
                pass

    def _ensure_dashboard_panel(self):
        if self.dashboard_panel is not None:
            return self.dashboard_panel
        from panels.dashboard_panel import DashboardPanel
        panel = DashboardPanel(self.language)
        panel.navigate_requested.connect(self._show_panel)
        panel.open_credit.connect(lambda: self._show_panel(1))
        panel.open_sql.connect(lambda: self._show_panel(2))
        panel.open_docx.connect(lambda: self._show_panel(3))
        panel.open_vin.connect(lambda: self._show_panel(4))
        panel.open_gateway.connect(lambda: self._show_panel(5))
        panel.open_ops.connect(lambda: self._show_panel(13))
        if hasattr(panel, 'open_ai_workbench'):
            panel.open_ai_workbench.connect(lambda: self._show_panel(SQL_DB_NAV_START))
        if hasattr(panel, 'open_requirements'):
            panel.open_requirements.connect(lambda: self._show_panel(10))
        if hasattr(panel, 'create_requirement'):
            panel.create_requirement.connect(self._on_web_create_requirement)
        if hasattr(panel, 'open_requirement'):
            panel.open_requirement.connect(self._open_requirement_from_dashboard)
        if getattr(self, '_web_shell_enabled', False) and getattr(self, '_dash_web', None) is not None:
            # Stack[0] = holder：0=V2 Web 首页  1=原生首页（加载失败/关闭 web 壳时回退显示）
            from PyQt6.QtWidgets import QStackedWidget as _QSW
            self._dash_holder = _QSW()
            self._dash_holder.addWidget(self._dash_web)
            self._dash_holder.addWidget(panel)
            self._dash_holder.setCurrentIndex(0)
            self._mount_panel(0, self._dash_holder)
            if hasattr(self._dash_web, 'web_view') and hasattr(self._dash_web.web_view, 'loadFinished'):
                self._dash_web.web_view.loadFinished.connect(lambda ok: (not ok) and self._disable_web_shell_live('dashboard_load_failed'))
        else:
            self._mount_panel(0, panel)
        self.dashboard_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_credit_panel(self):
        if self.credit_panel is not None:
            return self.credit_panel
        from panels.credit_panel import CreditCodePanel
        panel = CreditCodePanel()
        self._mount_panel(1, panel)
        self.credit_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_sql_panel(self):
        if self.sql_panel is not None:
            return self.sql_panel
        from panels.sql_panel import SqlToolPanel
        panel = SqlToolPanel()
        panel.task_completed.connect(self._record_success)
        panel.release_saved.connect(self._after_home_action_change)
        self._mount_panel(2, panel)
        self.sql_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_docx_panel(self):
        if self.docx_panel is not None:
            return self.docx_panel
        from panels.docx_panel import DocxUpdatePanel
        panel = DocxUpdatePanel(self.language)
        panel.task_completed.connect(self._record_success)
        self._mount_panel(3, panel)
        self.docx_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_vin_panel(self):
        if self.vin_panel is not None:
            return self.vin_panel
        from panels.vin_panel import VinPanel
        panel = VinPanel(self.language)
        self._mount_panel(4, panel)
        self.vin_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_gateway_panel(self):
        if self.gateway_panel is not None:
            return self.gateway_panel
        from panels.gateway_panel import GatewayDecodePanel
        panel = GatewayDecodePanel(self.language)
        panel.open_format_xml.connect(self._open_format_xml)
        panel.open_interface_debug.connect(lambda: self._show_panel(12))
        self._mount_panel(5, panel)
        self.gateway_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_ops_panel(self):
        if self.ops_panel is not None:
            return self.ops_panel
        from panels.ops_panel import OpsPanel
        panel = OpsPanel(self.language)
        panel.send_to_ops_log.connect(self._send_ops_command_to_log)
        panel.open_ai_log_workspace.connect(self._open_ops_command_in_ai_log)
        self._mount_panel(6, panel)
        self.ops_panel = panel
        self._apply_panel_chrome(panel)
        if self._settings:
            try:
                panel.set_copy_feedback_duration(self._settings.get('copy_feedback_ms', 1500))
            except Exception:
                pass
        return panel

    def _send_ops_command_to_log(self, command: str):
        panel = self._ensure_ops_log_panel()
        self._show_panel(12)
        if hasattr(panel, 'receive_command_from_library'):
            panel.receive_command_from_library(command)
        self.status_bar.showMessage(
            '已填入「日志排查」终端命令栏（未自动执行，核对后回车运行）'
            if self.language == 'zh' else
            'Filled into Log Investigation terminal input (review before running)',
            5000,
        )

    def _open_ops_command_in_ai_log(self, prompt: str):
        panel = self._ensure_ops_log_panel()
        self._show_panel(12)
        if hasattr(panel, 'open_ai_workspace_with_prompt'):
            panel.open_ai_workspace_with_prompt(prompt)
        self.status_bar.showMessage(
            '已切换到「AI 日志与系统排查」并带入当前命令上下文'
            if self.language == 'zh' else
            'Opened AI Log Investigation with command context',
            4500,
        )

    def _ensure_settings_panel(self):
        if self.settings_panel is not None:
            return self.settings_panel
        from panels.settings_panel import SettingsPanel
        panel = SettingsPanel(self._settings, self.language)
        panel.settings_changed.connect(self._apply_settings)
        panel.reset_floating_position.connect(self._reset_floating_position)
        panel.layout_prefs_reset.connect(self._on_layout_prefs_reset)
        panel.connections_imported.connect(self._on_connections_imported)
        panel.models_changed.connect(lambda: self._on_connections_imported({'models'}))
        self._mount_panel(7, panel)
        self.settings_panel = panel
        self._apply_panel_chrome(panel)
        # 与日报/悬浮栏的交叉信号在对方就绪后再接
        self._try_wire_settings_cross()
        return panel

    def _ensure_personal_panel(self):
        if self.personal_panel is not None:
            return self.personal_panel
        from panels.personal_panel import PersonalPanel
        panel = PersonalPanel(self.language)
        panel.reminder_due.connect(self._show_private_notification)
        panel.reports_changed.connect(self._on_personal_reports_changed)
        self._mount_panel(8, panel)
        self.personal_panel = panel
        self._apply_panel_chrome(panel)
        self._try_wire_settings_cross()
        return panel

    def _ensure_requirement_panel(self):
        if self.requirement_panel is not None:
            return self.requirement_panel
        from panels.requirement_panel import RequirementPanel
        panel = RequirementPanel(self.language)
        panel.send_to_sql.connect(self._receive_requirement_sql)
        panel.send_to_docx.connect(self._receive_requirement_docx)
        panel.add_to_daily.connect(self._add_requirement_to_daily)
        panel.open_system_config.connect(self._open_system_config)
        panel.open_release_prep.connect(self._open_release_prep)
        panel.requirement_saved.connect(self._push_dashboard_summary)
        panel.requirements_changed.connect(self._push_dashboard_summary)
        if self.dashboard_panel is not None and hasattr(self.dashboard_panel, 'requirements_updated'):
            self.dashboard_panel.requirements_updated.connect(panel.reload_requirements)
        self._mount_panel(9, panel)
        self.requirement_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_format_panel(self):
        if self.format_panel is not None:
            return self.format_panel
        from panels.format_panel import FormatToolsPanel
        panel = FormatToolsPanel(self.language)
        panel.send_to_data_center.connect(self._open_sql_in_data_center)
        self._mount_panel(10, panel)
        self.format_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _try_wire_settings_cross(self):
        """设置 ↔ 日报提醒 / 悬浮栏：双方都创建后才接线。"""
        settings = self.settings_panel
        personal = self.personal_panel
        if settings is not None and not getattr(self, '_wired_main_reminder', False):
            if hasattr(settings, 'reminder_settings_changed'):
                settings.reminder_settings_changed.connect(self._on_reminder_settings_changed)
                self._wired_main_reminder = True
        if settings is not None and personal is not None:
            if hasattr(settings, 'reminder_settings_changed') and not getattr(self, '_wired_reminder', False):
                settings.reminder_settings_changed.connect(personal.reload_reminder_settings)
                self._wired_reminder = True
        if settings is not None and self.quick_panel is not None and not getattr(self, '_wired_float', False):
            settings.floating_opacity_preview.connect(self.quick_panel.set_opacity)
            settings.edit_floating_shortcuts.connect(self._open_floating_shortcuts_editor)
            self._wired_float = True

    def _ensure_services(self):
        """托盘 / 热键 / 悬浮栏 / 防休眠（窗口显示后再建，缩短白屏前耗时）。"""
        if self.quick_panel is None:
            from ui.quick_panel import QuickPanel
            self.quick_panel = QuickPanel(self, self.language)
            self.quick_panel.apply_preferences(
                self._settings['floating_opacity'], self._settings['floating_always_on_top']
            )
            self.quick_panel.apply_shortcuts(
                self._settings.get('floating_shortcuts'),
                private_unlocked=self._private_unlocked,
            )
            self._try_wire_settings_cross()
            if self._private_unlocked:
                self._apply_private_unlocked_ui(persist=False, navigate=False, status_message=False)
            if self._settings.get('floating_show_on_startup') and self._startup_ready:
                self.quick_panel.show()
        if self.tray_service is None:
            from ui.tray_service import TrayService
            self.tray_service = TrayService(self)
        if self.keep_awake_service is None:
            from ui.keep_awake_service import KeepAwakeService
            self.keep_awake_service = KeepAwakeService(self)
            self.keep_awake_service.apply_preferences(
                self._settings.get('keep_awake_enabled', False),
                self._settings.get('keep_awake_interval_minutes', 5),
            )
        if self.hotkey_service is None:
            self._setup_hotkeys()
        if getattr(self, '_daily_reminder_timer', None) is None:
            self._setup_daily_reminder_scheduler()

    def _panel_needs_create(self, nav_index: int) -> bool:
        nav_index = canonical_nav_index(nav_index)
        # 父级导航（SQL 控制台 / 模型）不创建面板
        if is_parent_nav(nav_index):
            return False
        # 对于 DB 子菜单索引，检查对应 DB 面板是否已创建
        if nav_is_db_slot(nav_index):
            slot = resolve_db_slot_index(nav_index)
            stack_i = STACK_DB_START + slot
            if stack_i >= len(_STACK_PANEL_ATTRS):
                return False
            return getattr(self, _STACK_PANEL_ATTRS[stack_i], None) is None
        stack = self._stack_index_for_nav(nav_index)
        if stack < 0 or stack >= len(_STACK_PANEL_ATTRS):
            return False
        return getattr(self, _STACK_PANEL_ATTRS[stack], None) is None

    def _ensure_panel_for_nav(self, nav_index: int):
        """按导航进入时确保对应面板已创建。父级不创建面板。"""
        nav_index = canonical_nav_index(nav_index)
        if is_parent_nav(nav_index):
            return None
        if nav_index == 14:
            return self._ensure_data_center_panel()
        if nav_index == CODE_MERGE_NAV:
            return self._ensure_code_merge_panel()
        if nav_is_db_slot(nav_index):
            return self._ensure_db_panel(nav_index)
        stack = self._stack_index_for_nav(nav_index)
        ensure_map = {
            0: self._ensure_dashboard_panel,
            1: self._ensure_credit_panel,
            2: self._ensure_sql_panel,
            3: self._ensure_docx_panel,
            4: self._ensure_vin_panel,
            5: self._ensure_gateway_panel,
            6: self._ensure_ops_panel,
            7: self._ensure_settings_panel,
            8: self._ensure_personal_panel,
            9: self._ensure_requirement_panel,
            10: self._ensure_format_panel,
            11: self._ensure_interface_debug_panel,
            12: self._ensure_ops_log_panel,
            13: self._ensure_model_chat_panel,
            14: self._ensure_agent_workbench_panel,
        }
        fn = ensure_map.get(stack)
        if fn is not None:
            return fn()
        return None

    def _interactive_boot_steps(self):
        zh = self.language == 'zh'
        return [
            ('正在加载设置…' if zh else 'Loading settings…', self._ensure_settings_panel),
            ('正在启动托盘与快捷键…' if zh else 'Starting tray…', self._ensure_services),
        ]

    def _warmup_boot_steps(self):
        zh = self.language == 'zh'
        # 已下线隐藏「加解密」(5) 并把「车辆 VIN」(4) 合并进「测试数据」(1)，减少启动预热开销
        return [
            ('测试数据' if zh else 'Test Data', self._ensure_credit_panel),
            ('命令库' if zh else 'Commands', self._ensure_ops_panel),
            ('发版联动' if zh else 'Release Link', self._ensure_sql_panel),
            ('接口文档' if zh else 'API docs', self._ensure_docx_panel),
            ('格式工具' if zh else 'Format tools', self._ensure_format_panel),
            ('需求管理' if zh else 'Requirements', self._ensure_requirement_panel),
            ('个人模块' if zh else 'Personal', self._ensure_personal_panel),
            ('模型聊天' if zh else 'Model chat', self._ensure_model_chat_panel),
            ('Agent 工作台' if zh else 'Agent workbench', self._ensure_agent_workbench_panel),
            ('接口排查' if zh else 'API debug', self._ensure_interface_debug_panel),
            ('日志排查' if zh else 'Log inspect', self._ensure_ops_log_panel),
            ('数据中心' if zh else 'Data center', self._ensure_data_center_panel),
        ]

    def _startup_import_steps(self):
        """保留兼容入口：五个纯本地模块现已纳入分阶段骨架预热（零外连）。"""
        return []

    def _web_shell_pending(self) -> bool:
        """WebEngine 首页与侧栏尚未完成加载与桥接握手时，暂停重型后台预热避免抢占主线程超时。"""
        return (
            bool(getattr(self, '_web_shell_enabled', False))
            and not bool(getattr(self, '_web_shell_ready_announced', False))
        )

    def _dismiss_startup_veil_now(self) -> None:
        veil = getattr(self, '_startup_veil', None)
        if veil is not None:
            try:
                veil.dismiss_now()
            except Exception:
                pass
            self._startup_veil = None

    def _resume_startup_warmup_after_web_shell(self) -> None:
        if not getattr(self, '_startup_waiting_web_shell', False):
            return
        self._startup_waiting_web_shell = False
        QTimer.singleShot(80, self._startup_tick)

    def _update_startup_progress(self, label: str) -> None:
        if self._startup_warmup_total <= 0 or self._user_navigated:
            return
        progress = round(self._startup_warmup_done / self._startup_warmup_total * 100)
        loading = getattr(self, '_startup_loading', None)
        if loading is None:
            return
        loading.set_progress(progress, label)

    def _become_interactive(self):
        """首页可用后先释放交互，后台预热使用独立的非阻塞进度提示。"""
        if self._startup_ready:
            return
        self._startup_ready = True
        if self._user_navigated or not self._web_shell_pending():
            self._hide_startup_loading()
        if self.quick_panel is not None:
            self.quick_panel.set_language(self.language)
            if self._settings.get('floating_show_on_startup'):
                self.quick_panel.show()
        if self.tray_service is not None:
            try:
                self.tray_service.set_language(self.language)
            except Exception:
                pass
        try:
            self._apply_settings(self._settings, persist=False)
        except Exception:
            pass
        self._apply_density_preferences(self._settings, apply_startup_sidebar=False)
        QTimer.singleShot(0, lambda: self._layout_controller.force(self.width(), self.height()))
        self.status_bar.showMessage(
            '离线工作台已就绪' if self.language == 'zh' else 'Offline workspace ready',
            3000,
        )

    def _startup_tick(self):
        """先等首页和导航就绪，遮罩退出后再分批预热其余面板。"""
        if self._shutting_down:
            self._startup_paused_for_exit = True
            return
        veil = getattr(self, '_startup_veil', None)
        veil_active = veil is not None and veil.is_active
        interactive = self._interactive_boot_steps()
        if self._boot_step < len(interactive):
            message, action = interactive[self._boot_step]
            if veil_active:
                veil.set_progress(15.0 + self._boot_step * 30.0, message)
            elif not self._user_navigated:
                self._show_startup_loading(message)
            try:
                action()
            except Exception as exc:
                self._startup_failures += 1
                self.status_bar.showMessage(f'模块加载异常：{exc}', 5000)
            self._boot_step += 1
            QTimer.singleShot(20, self._startup_tick)
            return
        if not self._startup_ready:
            self._become_interactive()
        if self._web_shell_pending():
            self._startup_waiting_web_shell = True
            if veil_active:
                veil.set_progress(
                    75.0,
                    '正在加载首页与导航界面…' if self.language == 'zh' else 'Loading dashboard & chrome…',
                )
            return
        if veil_active:
            # Let the fade finish without a heavy panel constructor blocking the GUI thread.
            veil.dismissed.connect(self._startup_tick)
            veil.capture_blurred_backdrop()
            veil.complete_and_reveal('首页已就绪' if self.language == 'zh' else 'Dashboard ready')
            return
        warmup = self._warmup_boot_steps()
        imports = self._startup_import_steps()
        if self._startup_interactive_at is None:
            self._startup_veil = None
            self._startup_interactive_at = time.perf_counter()
            self._startup_warmup_total = len(warmup) + len(imports)
            if not self._user_navigated:
                self._show_startup_loading(
                    '正在后台预热模块…' if self.language == 'zh' else 'Warming up modules…'
                )
            QTimer.singleShot(60, self._startup_tick)
            return
        if self._startup_warmup_started_at is None:
            self._startup_warmup_started_at = time.perf_counter()

        warmup_index = self._boot_step - len(interactive)
        if warmup_index < len(warmup):
            label, action = warmup[warmup_index]
            if not self._user_navigated:
                self.status_bar.showMessage(
                    f'后台预热{label}…' if self.language == 'zh' else f'Warming up {label}…', 1500)
            t0 = time.perf_counter()
            try:
                action()
            except Exception as exc:
                self._startup_failures += 1
                self.status_bar.showMessage(f'模块加载异常：{exc}', 5000)
            self._startup_panel_timings[label] = round((time.perf_counter() - t0) * 1000)
            self._boot_step += 1
            self._startup_warmup_done += 1
            self._update_startup_progress(
                f'正在预热 {label}（{self._startup_warmup_done}/{self._startup_warmup_total}）…'
                if self.language == 'zh'
                else f'Warming up {label} ({self._startup_warmup_done}/{self._startup_warmup_total})…'
            )
            QTimer.singleShot(60, self._startup_tick)
            return

        import_index = warmup_index - len(warmup)
        if import_index < len(imports):
            label, module_name = imports[import_index]
            try:
                importlib.import_module(module_name)
            except Exception as exc:
                self._startup_failures += 1
                self.status_bar.showMessage(f'模块预加载异常：{exc}', 5000)
            self._boot_step += 1
            self._startup_warmup_done += 1
            self._update_startup_progress(
                f'准备{label}…' if self.language == 'zh' else f'Preparing {label}…'
            )
            QTimer.singleShot(60, self._startup_tick)
            return

        self._finish_startup()

    def _apply_language_to_created_panels(self):
        for panel in self._iter_created_panels():
            if hasattr(panel, 'set_language'):
                try:
                    panel.set_language(self.language)
                except Exception:
                    pass

    def _complete_startup_sync(self):
        """测试/同步模式：一次建齐常用面板（接口/日志仍按需；已下线的加解密不再创建）。"""
        self._ensure_settings_panel()
        self._ensure_credit_panel()
        self._ensure_ops_panel()
        self._ensure_sql_panel()
        self._ensure_docx_panel()
        self._ensure_format_panel()
        self._ensure_requirement_panel()
        self._ensure_personal_panel()
        self._ensure_services()
        self._finish_startup()

    def _finish_startup(self):
        self._startup_all_done = True
        self._become_interactive()
        if not self._user_navigated:
            self._apply_language_to_created_panels()
        self._hide_startup_loading()
        if not getattr(self, '_announcement_checked', False):
            self._announcement_checked = True
            QTimer.singleShot(450, self._maybe_show_release_announcement)
        finished_at = time.perf_counter()
        self._startup_metrics['interactive_ms'] = round(
            ((self._startup_interactive_at or finished_at) - self._startup_started_at) * 1000
        )
        self._startup_metrics['ready_ms'] = round(
            (finished_at - self._startup_started_at) * 1000
        )
        if self._startup_warmup_started_at is not None:
            self._startup_metrics['warmup_ms'] = round(
                (finished_at - self._startup_warmup_started_at) * 1000
            )
        self._startup_metrics['preloaded_panels'] = self._startup_warmup_done
        self._startup_metrics['startup_failures'] = self._startup_failures
        if self._startup_panel_timings:
            slowest = max(self._startup_panel_timings.items(), key=lambda kv: kv[1])
            self._startup_metrics['slowest_panel'] = f'{slowest[0]}:{slowest[1]}ms'
        log_web_event('startup_ready', **self._startup_metrics)

    def _create_prism_sidebar(self):
        """Create the native fallback rail from the authoritative nav DTO.

        The PrismSidebar owns navigation presentation and native group menus;
        this small host wrapper keeps the existing visible author unlock,
        user menu and collapse affordances reachable without keeping a hidden
        legacy widget alive.
        """
        from ui.page_chrome import FloatingSurfaceHost
        from ui.prism_sidebar import PrismSidebar

        card = QFrame()
        card.setObjectName('sidebar-floating-card')
        card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        prism = PrismSidebar(
            self._build_web_nav_model(),
            language=self.language,
            parent=card,
        )
        prism.setObjectName('prism-sidebar')
        prism.navigate_requested.connect(self._show_panel)
        prism.palette_requested.connect(self._open_quick_panel)
        self._prism_sidebar = prism
        card_layout.addWidget(prism, 1)

        shell = FloatingSurfaceHost(card, radius=18, margins=(12, 12, 10, 12))
        shell.setObjectName('sidebar')
        shell.setFixedWidth(248)

        self._sidebar = shell
        self._brand_block = prism.findChild(QFrame, 'sidebar-brand')
        self.brand_icon = getattr(prism, '_brand_mark', prism)
        self.sidebar_title = getattr(prism, '_brand_text', None)
        self._refresh_brand_icon()
        # The common controls live in the title bar so they remain reachable
        # when the Web sidebar occupies the visible stack page.
        self.author_label = self.version_label
        self.language_label = QLabel()
        self.language_label.hide()
        self.language_combo = QComboBox()
        self.language_combo.hide()
        size_combo(self.language_combo, 'sm')
        self.language_combo.addItems(['中文', 'English'])
        self.language_combo.currentIndexChanged.connect(self._set_language)
        self.float_hint = QLabel('Ctrl + Shift + P')
        self.float_hint.hide()
        self.build_date_label = QLabel(f'更新 {APP_BUILD_DATE}')
        self.build_date_label.hide()

        self._sql_console_expanded = bool(self._settings.get('sidebar_expanded_sql', True))
        self._ai_expanded = bool(self._settings.get('sidebar_expanded_ai', True))
        self._sql_subnav_container = None
        self._ai_subnav_container = None
        self._sql_subnav_layout = None
        self._ai_subnav_layout = None
        self._sql_expand_btn = None
        self._ai_expand_btn = None
        self._db_subnav_indices = []
        self._sql_subnav_buttons = {}
        self._ai_subnav_buttons = {}
        self._group_labels = {}
        self._nav_order = []
        self.nav_buttons = [None] * 48
        self._sync_prism_sidebar_index()
        self._rebuild_user_menu()
        return shell

    def _sync_prism_sidebar_index(self) -> None:
        """Expose PrismSidebar buttons through the established MainWindow names."""
        sidebar = getattr(self, '_prism_sidebar', None)
        if sidebar is None:
            return
        self.nav_buttons = [None] * 48
        self._nav_order = []
        for index, button in getattr(sidebar, '_buttons', {}).items():
            if 0 <= int(index) < len(self.nav_buttons):
                self.nav_buttons[int(index)] = button
                self._nav_order.append(int(index))
        for group in sidebar.nav_model.get('groups', []):
            key = str(group.get('key', ''))
            parent_index = None
            if ':' in key:
                try:
                    parent_index = int(key.rsplit(':', 1)[1])
                except ValueError:
                    parent_index = None
            if parent_index in (SQL_CONSOLE_NAV, AI_PARENT_NAV):
                button = getattr(sidebar, '_group_buttons', {}).get(key)
                if button is not None:
                    self.nav_buttons[parent_index] = button
                    self._nav_order.append(parent_index)
        settings_button = getattr(sidebar, '_settings_button', None)
        if settings_button is not None:
            self.nav_buttons[7] = settings_button
        self.settings_button = settings_button

    def _create_legacy_sidebar(self):
        sidebar = QFrame()
        sidebar.setObjectName('sidebar')
        self._sidebar = sidebar
        sidebar.setFixedWidth(248)
        outer = QVBoxLayout(sidebar)
        outer.setContentsMargins(12, 14, 12, 12)
        outer.setSpacing(0)

        # 品牌区
        brand_block = QFrame()
        brand_block.setObjectName('sidebar-brand')
        brand_block.setFixedHeight(64)
        self._brand_block = brand_block
        brand_layout = QHBoxLayout(brand_block)
        brand_layout.setContentsMargins(8, 8, 8, 8)
        brand_layout.setSpacing(10)
        self.brand_icon = QLabel()
        self.brand_icon.setObjectName('sidebar-brand-icon')
        self.brand_icon.setFixedSize(36, 36)
        self.brand_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._refresh_brand_icon()
        brand_layout.addWidget(self.brand_icon)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(0)
        brand = QLabel(APP_NAME)
        brand.setObjectName('sidebar_title')
        self.sidebar_title = brand
        # 常驻只显示作者；版本/构建/彩蛋进 tooltip（双击仍解锁）
        self.version_label = QLabel('作者：Lihp')
        self.version_label.setObjectName('sidebar_version')
        self.version_label.setToolTip(
            f'版本：{app_version_text()}\n更新日期：{APP_BUILD_DATE}\n双击解锁私人彩蛋'
        )
        brand_text.addWidget(brand)
        brand_text.addWidget(self.version_label)
        brand_layout.addLayout(brand_text, 1)
        brand_block.setToolTip(
            f'{APP_NAME} {app_version_text()}\n作者：Lihp\n更新：{APP_BUILD_DATE}\n双击作者行可解锁私人彩蛋'
        )
        outer.addWidget(brand_block)

        # 可滚动导航
        scroll = QScrollArea()
        scroll.setObjectName('sidebar-scroll')
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        nav_host = QWidget()
        nav_host.setObjectName('sidebar-nav-host')
        self._nav_layout = QVBoxLayout(nav_host)
        self._nav_layout.setContentsMargins(0, 10, 0, 0)
        self._nav_layout.setSpacing(2)

        # 14 Data Center is a direct page; 15 remains the AI group header.
        self.nav_buttons = [None] * 48
        self._group_labels = {}
        self._nav_order = []
        self._sql_subnav_container = None
        self._sql_subnav_buttons = {}
        self._sql_console_expanded = bool(self._settings.get('sidebar_expanded_sql', True))
        self._db_subnav_indices = []
        self._ai_subnav_container = None
        self._ai_subnav_buttons = {}
        self._ai_expanded = bool(self._settings.get('sidebar_expanded_ai', True))

        for group_key, items in NAV_MODEL:
            section = QLabel()
            section.setObjectName('sidebar-section')
            self._group_labels[group_key] = section
            self._nav_layout.addWidget(section)
            for nav_index, _zh, _en, icon_role in items:
                if nav_index == 15:
                    # 模型 → 可折叠组（header + 聊天/工作子项）
                    self._render_ai_group()
                    continue
                button = QPushButton()
                button.setObjectName('nav-btn')
                button.setCheckable(True)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.setProperty('navIndex', nav_index)
                button.clicked.connect(lambda checked=False, value=nav_index: self._show_panel(value))
                apply_icon(button, icon_role, size=20)
                self._nav_layout.addWidget(button)
                self.nav_buttons[nav_index] = button
                self._nav_order.append(nav_index)

        self._nav_layout.addStretch(1)
        scroll.setWidget(nav_host)
        outer.addWidget(scroll, 1)

        # 折叠/展开切换按钮（居中，在分界线上方）
        collapse_row = QHBoxLayout()
        collapse_row.setContentsMargins(0, 4, 0, 2)
        collapse_row.addStretch(1)
        self._collapse_btn = QPushButton()
        self._collapse_btn.setObjectName('sidebar-collapse-btn')
        self._collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._collapse_btn.setFixedSize(26, 26)
        apply_icon(self._collapse_btn, 'collapse', size=14)
        self._collapse_btn.setToolTip('收起导航栏' if self.language == 'zh' else 'Collapse sidebar')
        self._collapse_btn.clicked.connect(self._toggle_nav_collapse)
        collapse_row.addWidget(self._collapse_btn)
        collapse_row.addStretch(1)
        outer.addLayout(collapse_row)

        # 分界线（全宽）
        footer_sep = QFrame()
        footer_sep.setObjectName('sidebar-sep')
        footer_sep.setFixedHeight(1)
        outer.addWidget(footer_sep)

        # 底部：设置 + 用户芯片
        footer = QHBoxLayout()
        self._sidebar_footer_layout = footer
        footer.setContentsMargins(0, 8, 0, 0)
        footer.setSpacing(8)
        self.settings_button = QPushButton()
        self.settings_button.setObjectName('nav-btn-settings')
        self.settings_button.setCheckable(True)
        self.settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_button.clicked.connect(lambda checked=False: self._show_panel(7))
        apply_icon(self.settings_button, 'settings', size=20)
        self.nav_buttons[7] = self.settings_button
        footer.addWidget(self.settings_button, 1)

        self.user_chip = QToolButton()
        self.user_chip.setObjectName('user-chip')
        self.user_chip.setText(_user_initials(self._settings.get('home_username')))
        self.user_chip.setToolTip('账户与偏好 · Ctrl+Shift+P 悬浮栏')
        self.user_chip.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.user_chip.setFixedSize(32, 32)
        self._user_menu = QMenu(self)
        self.user_chip.setMenu(self._user_menu)
        footer.addWidget(self.user_chip, 0, Qt.AlignmentFlag.AlignBottom)
        outer.addLayout(footer)

        # 兼容旧属性（彩蛋/语言）— 隐藏控件仍供逻辑使用
        self.author_label = QLabel('Author · Lihp')
        self.author_label.hide()
        self.language_label = QLabel()
        self.language_label.hide()
        self.language_combo = QComboBox()
        self.language_combo.hide()
        size_combo(self.language_combo, 'sm')
        self.language_combo.addItems(['中文', 'English'])
        self.language_combo.currentIndexChanged.connect(self._set_language)
        self.float_hint = QLabel('Ctrl + Shift + P')
        self.float_hint.hide()
        self.build_date_label = QLabel(f'更新 {APP_BUILD_DATE}')
        self.build_date_label.hide()
        self._rebuild_user_menu()
        return sidebar

    def _render_sql_console_group(self):
        """渲染 SQL 控制台为可折叠导航组（header + 6 固定数据库子项）。"""
        zh = self.language == 'zh'
        header = QPushButton()
        header.setObjectName('nav-btn')
        header.setCheckable(False)
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        header.setProperty('navIndex', 14)
        header.setProperty('sqlConsoleHeader', True)
        apply_icon(header, 'database', size=20)
        header.clicked.connect(lambda: self._toggle_sql_console())
        self.nav_buttons[14] = header
        self._nav_order.append(14)

        self._sql_expand_btn = QToolButton()
        self._sql_expand_btn.setObjectName('nav-sub-expand')
        self._sql_expand_btn.setCheckable(True)
        self._sql_expand_btn.setChecked(self._sql_console_expanded)
        self._sql_expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sql_expand_btn.setFixedSize(18, 18)
        apply_icon(self._sql_expand_btn, 'collapse' if self._sql_console_expanded else 'expand', size=10)
        self._sql_expand_btn.setToolTip(
            '收起数据库列表' if zh else 'Collapse DB list'
        )
        self._sql_expand_btn.clicked.connect(self._toggle_sql_console)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 8, 0)
        row.setSpacing(4)
        row.addWidget(header, 1)
        row.addWidget(self._sql_expand_btn, 0)
        wrapper = QWidget()
        wrapper.setObjectName('sql-console-header-row')
        wrapper.setLayout(row)
        self._nav_layout.addWidget(wrapper)

        self._sql_subnav_container = QFrame()
        self._sql_subnav_container.setObjectName('sql-subnav')
        self._sql_subnav_container.setVisible(self._sql_console_expanded)
        sub_l = QVBoxLayout(self._sql_subnav_container)
        sub_l.setContentsMargins(20, 2, 8, 4)
        sub_l.setSpacing(1)
        self._sql_subnav_layout = sub_l
        self._nav_layout.addWidget(self._sql_subnav_container)
        self._rebuild_sql_console_subnav()

    def _render_ai_group(self):
        """渲染"模型"为可折叠导航组（header + 聊天/工作子项）。"""
        zh = self.language == 'zh'
        header = QPushButton()
        header.setObjectName('nav-btn')
        header.setCheckable(False)
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        header.setProperty('navIndex', 15)
        header.setProperty('aiHeader', True)
        apply_icon(header, 'chat', size=20)
        header.clicked.connect(lambda: self._toggle_ai_group())
        self.nav_buttons[15] = header
        self._nav_order.append(15)

        self._ai_expand_btn = QToolButton()
        self._ai_expand_btn.setObjectName('nav-sub-expand')
        self._ai_expand_btn.setCheckable(True)
        self._ai_expand_btn.setChecked(self._ai_expanded)
        self._ai_expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ai_expand_btn.setFixedSize(18, 18)
        apply_icon(self._ai_expand_btn, 'collapse' if self._ai_expanded else 'expand', size=10)
        self._ai_expand_btn.setToolTip('收起模型子菜单' if zh else 'Collapse AI menu')
        self._ai_expand_btn.clicked.connect(self._toggle_ai_group)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 8, 0)
        row.setSpacing(4)
        row.addWidget(header, 1)
        row.addWidget(self._ai_expand_btn, 0)
        wrapper = QWidget()
        wrapper.setObjectName('ai-header-row')
        wrapper.setLayout(row)
        self._nav_layout.addWidget(wrapper)

        self._ai_subnav_container = QFrame()
        self._ai_subnav_container.setObjectName('sql-subnav')
        self._ai_subnav_container.setVisible(self._ai_expanded)
        sub_l = QVBoxLayout(self._ai_subnav_container)
        sub_l.setContentsMargins(20, 2, 8, 4)
        sub_l.setSpacing(1)
        self._ai_subnav_layout = sub_l
        self._nav_layout.addWidget(self._ai_subnav_container)
        # 子项：聊天(16)、工作(17)
        for nav_index, icon_role in ((AI_CHAT_NAV, 'chat'), (AI_WORKBENCH_NAV, 'workbench')):
            btn = QPushButton()
            btn.setObjectName('nav-sub-item')
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty('navIndex', nav_index)
            apply_icon(btn, icon_role, size=16)
            btn.clicked.connect(lambda checked=False, ni=nav_index: self._show_panel(ni))
            self._ai_subnav_layout.addWidget(btn)
            self.nav_buttons[nav_index] = btn
            self._ai_subnav_buttons[nav_index] = btn

    def _toggle_sql_console(self):
        """展开/折叠 SQL 控制台数据库子菜单。"""
        if getattr(self, '_prism_sidebar', None) is not None:
            self._sql_console_expanded = not self._sql_console_expanded
            self._persist_sidebar_expand()
            self._show_prism_group_menu(SQL_CONSOLE_NAV)
            return
        self._sql_console_expanded = not self._sql_console_expanded
        if self._sql_subnav_container:
            self._sql_subnav_container.setVisible(self._sql_console_expanded)
        self._sql_expand_btn.setChecked(self._sql_console_expanded)
        zh = self.language == 'zh'
        apply_icon(self._sql_expand_btn, 'collapse' if self._sql_console_expanded else 'expand', size=10)
        self._sql_expand_btn.setToolTip(
            '收起数据库列表' if zh and self._sql_console_expanded else
            '展开数据库列表' if zh else
            'Collapse DB list' if self._sql_console_expanded else 'Expand DB list'
        )
        self._persist_sidebar_expand()

    def _toggle_ai_group(self):
        """展开/折叠模型子菜单（聊天/工作）。"""
        if getattr(self, '_prism_sidebar', None) is not None:
            self._ai_expanded = not self._ai_expanded
            self._persist_sidebar_expand()
            self._show_prism_group_menu(AI_PARENT_NAV)
            return
        self._ai_expanded = not self._ai_expanded
        if self._ai_subnav_container:
            self._ai_subnav_container.setVisible(self._ai_expanded)
        self._ai_expand_btn.setChecked(self._ai_expanded)
        zh = self.language == 'zh'
        apply_icon(self._ai_expand_btn, 'collapse' if self._ai_expanded else 'expand', size=10)
        self._ai_expand_btn.setToolTip(
            '收起模型子菜单' if zh and self._ai_expanded else
            '展开模型子菜单' if zh else
            'Collapse AI menu' if self._ai_expanded else 'Expand AI menu'
        )
        self._persist_sidebar_expand()

    def _show_prism_group_menu(self, parent_index: int) -> None:
        sidebar = getattr(self, '_prism_sidebar', None)
        if sidebar is None:
            return
        for group in sidebar.nav_model.get('groups', []):
            key = str(group.get('key', ''))
            if key.endswith(f':{int(parent_index)}'):
                sidebar.show_group_menu(key)
                return

    def _persist_sidebar_expand(self):
        """持久化 SQL 控制台 / 模型两组折叠状态。"""
        try:
            self._settings['sidebar_expanded_sql'] = bool(self._sql_console_expanded)
            self._settings['sidebar_expanded_ai'] = bool(self._ai_expanded)
            from config import save_settings
            self._settings = save_settings(self._settings)
        except Exception:
            pass

    def _rebuild_sql_console_subnav(self):
        """重建 SQL 控制台数据库子菜单（固定 6 面板，v3.0）。"""
        if self._sql_subnav_layout is None:
            return
        while self._sql_subnav_layout.count():
            child = self._sql_subnav_layout.takeAt(0)
            if child.widget():
                child.widget().setParent(None)
                child.widget().deleteLater()
        self._sql_subnav_buttons.clear()
        self._db_subnav_indices.clear()
        for name_zh, dialect, nav_index, icon_role in FIXED_DB_PAGES:
            btn = QPushButton()
            btn.setObjectName('nav-sub-item')
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty('navIndex', nav_index)
            btn.setProperty('dbDialect', dialect)
            apply_icon(btn, icon_role, size=16)
            btn.clicked.connect(lambda checked=False, ni=nav_index: self._show_panel(ni))
            self._sql_subnav_layout.addWidget(btn)
            self.nav_buttons[nav_index] = btn
            self._sql_subnav_buttons[nav_index] = btn
            self._db_subnav_indices.append(nav_index)
        self._refresh_nav_texts_db()

    def _refresh_nav_texts_db(self):
        """刷新侧栏 DB 子菜单的文案和图标（语言切换时）。"""
        if self._nav_icon_only:
            return
        zh = self.language == 'zh'
        for name_zh, dialect, nav_index, icon_role in FIXED_DB_PAGES:
            btn = self._sql_subnav_buttons.get(nav_index)
            if btn is not None:
                btn.setText(name_zh)
        # 模型子菜单文案
        if hasattr(self, '_ai_subnav_buttons'):
            chat_btn = self._ai_subnav_buttons.get(AI_CHAT_NAV)
            if chat_btn is not None:
                chat_btn.setText('聊天' if zh else 'Chat')
            work_btn = self._ai_subnav_buttons.get(AI_WORKBENCH_NAV)
            if work_btn is not None:
                work_btn.setText('工作' if zh else 'Work')

    def _active_db_context(self) -> dict | None:
        """返回当前活跃的数据库连接上下文（供模型对话面板感知）。"""
        current = getattr(self, '_current_nav_index', None)
        if current == 14:
            panel = getattr(self, _DATA_CENTER_ATTR, None)
            if panel is not None and hasattr(panel, 'active_connection_profile'):
                try:
                    ctx = panel.active_connection_profile()
                    return dict(ctx) if isinstance(ctx, dict) else None
                except Exception:
                    return None
        if current is not None and nav_is_db_slot(current):
            panel = self._ensure_db_panel(current)
            if panel is not None and hasattr(panel, '_current_conn'):
                try:
                    ctx = panel._current_conn()
                    return dict(ctx) if isinstance(ctx, dict) else None
                except Exception:
                    return None
        return None

    def _ensure_db_panel(self, nav_index: int):
        """确保六数据库面板按 dialect 创建（Oracle/MySQL/OceanBase/达梦复用 AiWorkbenchPanel）。"""
        slot = resolve_db_slot_index(nav_index)
        stack_index = STACK_DB_START + slot
        if stack_index >= len(_STACK_PANEL_ATTRS):
            return None
        attr = _STACK_PANEL_ATTRS[stack_index]
        panel = getattr(self, attr, None)
        if panel is not None:
            return panel
        dialect = dialect_for_nav(nav_index)
        if dialect in ('oracle', 'mysql', 'oceanbase', 'dameng'):
            from panels.ai_workbench_panel import AiWorkbenchPanel
            panel = AiWorkbenchPanel(self.language, dialect=dialect)
        elif dialect == 'redis':
            from panels.db_redis_panel import RedisWorkbenchPanel
            panel = RedisWorkbenchPanel(self.language)
        elif dialect == 'mongodb':
            from panels.db_mongodb_panel import MongoDBWorkbenchPanel
            panel = MongoDBWorkbenchPanel(self.language)
        else:
            return None
        self._mount_panel(stack_index, panel)
        setattr(self, attr, panel)
        self._apply_panel_chrome(panel)
        return panel

    def _rebuild_user_menu(self):
        menu = self._user_menu
        menu.clear()
        zh = self.language == 'zh'
        ver = menu.addAction(f'{APP_NAME} {app_version_text()} · 作者 Lihp' if zh else f'{APP_NAME} {app_version_text()} · by Lihp')
        ver.setEnabled(False)
        menu.addSeparator()
        lang_menu = menu.addMenu('语言' if zh else 'Language')
        act_zh = lang_menu.addAction('中文')
        act_en = lang_menu.addAction('English')
        act_zh.triggered.connect(lambda: self._set_language(0))
        act_en.triggered.connect(lambda: self._set_language(1))
        hotkey = menu.addAction('悬浮栏  Ctrl+Shift+P' if zh else 'Floating bar  Ctrl+Shift+P')
        hotkey.triggered.connect(self.toggle_quick_panel)
        jot_act = menu.addAction('随手记（记录今日工作）' if zh else 'Quick Jot (Log Today)')
        jot_act.triggered.connect(self.open_quick_jot)
        menu.addSeparator()
        about = menu.addAction('关于' if zh else 'About')
        about.triggered.connect(self._show_about)
        if not self._private_unlocked:
            unlock = menu.addAction('解锁私人工具…' if zh else 'Unlock private tools…')
            unlock.triggered.connect(self._unlock_private_tools)
        help_act = menu.addAction('使用说明' if zh else 'User Guide')
        help_act.triggered.connect(self._show_user_guide)
        whats_new_act = menu.addAction('更新公告' if zh else "What's New")
        whats_new_act.triggered.connect(lambda: self._show_release_announcement(from_startup=False))
        menu.addSeparator()
        quit_act = menu.addAction('退出软件' if zh else 'Exit')
        quit_act.triggered.connect(self.exit_application)

    def _maybe_show_release_announcement(self):
        """启动就绪后按需弹出最新版本更新公告（无头/测试或已选择不再提醒时静默跳过）。"""
        if self._shutting_down or not self.isVisible():
            return
        if os.environ.get('QT_QPA_PLATFORM') == 'offscreen' or os.environ.get('PENGTOOLS_NO_ANNOUNCEMENT') == '1':
            return
        try:
            from tools.release_notes import should_show_release_announcement
            if not should_show_release_announcement(self._settings):
                return
        except Exception:
            return
        self._show_release_announcement(from_startup=True)

    def _show_release_announcement(self, *, from_startup: bool = False):
        """打开版本更新公告弹窗，并在关闭时保存「本次更新不再提醒 / 永久关闭弹窗」偏好。"""
        from ui.release_notes_dialog import show_release_notes_dialog
        patch = show_release_notes_dialog(
            settings=self._settings,
            from_startup=from_startup,
            language=self.language,
            on_open_guide=self._show_user_guide,
            parent=self,
        )
        if not isinstance(patch, dict):
            return
        changed = any(self._settings.get(k) != v for k, v in patch.items())
        if changed:
            self._settings.update(patch)
            try:
                save_settings(self._settings)
            except Exception:
                pass
            sp = getattr(self, 'settings_panel', None)
            if sp is not None and isinstance(getattr(sp, '_loaded_settings', None), dict):
                sp._loaded_settings.update(patch)

    def _show_about(self):
        """帮助 / 左下角关于：趣味卡片版，带语录切换与使用说明直达。"""
        from ui.help_dialog import show_about_dialog
        show_about_dialog(
            app_name=APP_NAME,
            version_text=app_version_text(),
            build_date=APP_BUILD_DATE,
            language=self.language,
            on_open_guide=self._show_user_guide,
            parent=self,
        )
        self.status_bar.showMessage(
            f'{APP_NAME} {app_version_text()} · Lihp · {APP_BUILD_DATE}', 5000
        )

    def _show_user_guide(self):
        """左下角菜单：内置 HTML 使用说明（关于下方）。"""
        from ui.help_dialog import show_user_guide
        show_user_guide(parent=self, language=self.language)
        self.status_bar.showMessage(
            '已打开使用说明' if self.language == 'zh' else 'User guide opened', 3000
        )

    def nativeEvent(self, event_type, message):  # noqa: N802
        """Delegate only frame hit testing; Qt keeps close/system commands."""
        frame = getattr(self, '_window_frame', None)
        if frame is not None:
            handled, result = frame.native_event(event_type, message)
            if handled:
                return handled, result
        # PyQt6's QMainWindow.nativeEvent super-call can dereference a
        # platform pointer after a frameless flag change on Windows.  A false
        # result is the documented Qt hand-off for every message we do not
        # claim, and leaves WM_CLOSE/WM_SYSCOMMAND/Alt+F4 to the OS/Qt path.
        return False, 0

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        veil = getattr(self, '_startup_veil', None)
        if veil is not None and veil.is_active:
            veil.sync_to_host()
        if getattr(self, '_window_pinned', False):
            set_window_topmost_no_flicker(self, True)

    def changeEvent(self, event):  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, '_prism_title_bar'):
            self._prism_title_bar.set_maximized(self.isMaximized())
            self._refresh_shell_window_action_text()
            if getattr(self, '_window_pinned', False) and not self.isMinimized():
                set_window_topmost_no_flicker(self, True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_controller.observe(self.width(), self.height())

    def _on_layout_mode(self, mode: str, low_height: bool):
        self._layout_mode = mode
        # 手动折叠时强制 icon-only 模式
        if self._nav_collapsed:
            icon_only = True
            target_width = NAV_ICON
        else:
            force_expanded = bool(getattr(self, '_nav_force_expanded', False))
            icon_only = is_icon_nav(mode) and not force_expanded
            target_width = nav_width_for_mode('standard' if force_expanded and is_icon_nav(mode) else mode)
        self._sidebar.setFixedWidth(target_width)
        if getattr(self, '_sidebar_stack', None) is not None:
            self._sidebar_stack.setFixedWidth(target_width)
        self._nav_icon_only = icon_only
        if getattr(self, '_prism_title_bar', None) is not None:
            # 图标按钮：文字只放 tooltip，不占标题栏宽度
            self._collapse_btn.setText('')
            self._collapse_btn.setAccessibleName(
                ('展开全部菜单' if icon_only else '收起菜单') if self.language == 'zh'
                else ('Expand all menus' if icon_only else 'Collapse menus')
            )
        if getattr(self, '_prism_sidebar', None) is not None:
            self._prism_sidebar.set_icon_only(icon_only)
            self._sync_prism_sidebar_index()
            if hasattr(self._sidebar, 'set_card_margins'):
                if icon_only:
                    self._sidebar.set_card_margins(10, 12, 8, 12)
                else:
                    self._sidebar.set_card_margins(12, 12, 10, 12)
            self.version_label.setVisible(
                not icon_only and not low_height and not self.version_label.property('titlebarHidden')
            )
            self._collapse_btn.setToolTip(
                '展开导航栏' if self._nav_collapsed and self.language == 'zh' else
                'Expand navigation' if self._nav_collapsed else
                '收起导航栏' if self.language == 'zh' else 'Collapse navigation'
            )
            if icon_only:
                self._collapse_btn.setToolTip(
                    '展开导航栏' if self.language == 'zh' else 'Expand navigation'
                )
            margin = content_margin_for_mode(mode)
            inner_h = 16 if margin >= 16 else 12
            inner_top = 12 if margin >= 16 else 10
            inner_bottom = 14 if margin >= 16 else 12
            if hasattr(self, '_page_body_layout') and self._page_body_layout is not None:
                self._page_body_layout.setContentsMargins(inner_h, inner_top, inner_h, inner_bottom)
            if hasattr(self, '_context_header') and self._context_header is not None:
                self._context_header.set_horizontal_padding(inner_h)
                self._context_header.set_compact(is_icon_nav(mode))
            self.layout_mode_changed.emit(mode, low_height)
            return
        self._sidebar.layout().setContentsMargins(8 if icon_only else 12, 14,
                                                  8 if icon_only else 12, 12)
        for sub_layout in (self._sql_subnav_layout, self._ai_subnav_layout):
            if sub_layout is not None:
                sub_layout.setContentsMargins(0 if icon_only else 20, 2,
                                              0 if icon_only else 8, 4)
        for parent_index in (AI_PARENT_NAV,):
            self.nav_buttons[parent_index].parentWidget().layout().setContentsMargins(
                0, 0, 0 if icon_only else 8, 0)
        self._sidebar_footer_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if icon_only else QBoxLayout.Direction.LeftToRight)
        self._sidebar_footer_layout.setAlignment(
            self.settings_button, Qt.AlignmentFlag.AlignHCenter if icon_only else Qt.AlignmentFlag(0))
        self._sidebar_footer_layout.setAlignment(
            self.user_chip, Qt.AlignmentFlag.AlignHCenter if icon_only else Qt.AlignmentFlag.AlignBottom)
        margin = content_margin_for_mode(mode)
        if hasattr(self, '_page_body_layout') and self._page_body_layout is not None:
            self._page_body_layout.setContentsMargins(margin, margin, margin, margin)
        if hasattr(self, '_context_header') and self._context_header is not None:
            self._context_header.set_horizontal_padding(margin)
            self._context_header.set_compact(is_icon_nav(mode))
        # 分组标题 / 导航文字
        for key, label in self._group_labels.items():
            label.setVisible(not icon_only)
        for index, button in enumerate(self.nav_buttons):
            if button is None:
                continue
            # 图标模式：只显示图标
            if icon_only:
                button.setText('')
                button.setToolTip(self._nav_tooltip(index))
                button.setProperty('iconOnly', True)
            else:
                button.setProperty('iconOnly', False)
                button.setToolTip('')
            button.style().unpolish(button)
            button.style().polish(button)
        # 品牌副标题与标题
        if hasattr(self, 'sidebar_title') and self.sidebar_title is not None:
            self.sidebar_title.setVisible(not icon_only)
        self.version_label.setVisible(
            not icon_only and not low_height and not self.version_label.property('titlebarHidden')
        )
        self.brand_icon.setVisible(True)
        if hasattr(self, '_sql_expand_btn') and self._sql_expand_btn is not None:
            self._sql_expand_btn.setVisible(not icon_only)
        if hasattr(self, '_ai_expand_btn') and self._ai_expand_btn is not None:
            self._ai_expand_btn.setVisible(not icon_only)
        if icon_only:
            self.settings_button.setText('')
            self.settings_button.setToolTip('设置' if self.language == 'zh' else 'Settings')
            self.settings_button.setProperty('iconOnly', True)
        else:
            self.settings_button.setProperty('iconOnly', False)
            self.settings_button.setToolTip('')
        self.settings_button.style().unpolish(self.settings_button)
        self.settings_button.style().polish(self.settings_button)
        self.settings_button.setVisible(True)
        self.layout_mode_changed.emit(mode, low_height)
        # 刷新导航文案（非 icon 模式）
        if not icon_only:
            self._apply_nav_texts()

    def _set_nav_collapsed(self, collapsed: bool, *, persist: bool = False, force_expanded: bool = False) -> None:
        """应用侧栏折叠状态，不改变导航数组或面板映射。"""
        zh = self.language == 'zh'
        self._nav_collapsed = bool(collapsed)
        self._nav_force_expanded = bool(force_expanded and not collapsed)
        if self._nav_collapsed:
            apply_icon(self._collapse_btn, 'expand', size=14)
            self._collapse_btn.setToolTip('展开导航栏' if zh else 'Expand sidebar')
        else:
            apply_icon(self._collapse_btn, 'collapse', size=14)
            self._collapse_btn.setToolTip('收起导航栏' if zh else 'Collapse sidebar')
        self._sidebar.setProperty('collapsed', self._nav_collapsed)
        self._on_layout_mode(self._layout_mode, self._layout_controller.low_height)
        if persist:
            from config import save_settings
            self._settings['sidebar_collapsed'] = self._nav_collapsed
            self._settings = save_settings(self._settings)

    def _toggle_nav_collapse(self):
        """手动折叠/展开侧边栏导航。"""
        self._set_nav_collapsed(not self._nav_icon_only, persist=True, force_expanded=True)

    def _apply_density_preferences(self, settings, *, apply_startup_sidebar: bool = False) -> None:
        """将纯视觉偏好注入窗口，不重建任何业务面板。"""
        from ui.design_system import density_metrics

        density = str(settings.get('ui_density') or 'compact').strip().lower()
        metrics = density_metrics(density)
        self.setProperty('uiDensity', density)
        self.setProperty('uiControlHeight', metrics.control_height)
        self.setProperty('uiRowHeight', metrics.row_height)
        if apply_startup_sidebar:
            self._set_nav_collapsed(bool(settings.get('sidebar_collapsed', False)), persist=False)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    def _nav_tooltip(self, index: int) -> str:
        return display_name(index, self.language)

    def _refresh_brand_icon(self):
        try:
            from ui.theme_manager import ThemeManager
            accent = ThemeManager.instance().token('PRIMARY_ACTIVE')
        except Exception:
            accent = '#6C58D9'
        # 侧栏：36px 底板内 24px 品牌标识
        pix = brand_pixmap('app_mark', size=24, tint=accent)
        if pix.isNull():
            pix = brand_pixmap('floating', size=24, tint=accent)
        if not pix.isNull():
            self.brand_icon.setPixmap(pix)

    def _apply_nav_texts(self):
        zh = self.language == 'zh'
        if getattr(self, '_quick_panel_btn', None) is not None:
            self._quick_panel_btn.setText('搜索功能…   Ctrl+K' if zh else 'Search…   Ctrl+K')
            self._quick_panel_btn.setToolTip(
                '搜索并打开功能模块' if zh else 'Search and open a module'
            )
            self._quick_panel_btn.setMinimumWidth(220)
        if getattr(self, '_prism_sidebar', None) is not None:
            self._prism_sidebar.set_language(self.language)
            self._prism_sidebar.set_nav_model(self._build_web_nav_model())
            self._sync_prism_sidebar_index()
            self._prism_sidebar.set_current(self._current_nav_index)
            if getattr(self, '_prism_title_bar', None) is not None:
                self._prism_title_bar.set_language(self.language)
            if getattr(self, '_module_tabs', None) is not None:
                self._module_tabs.set_language(self.language)
            for bridge_name in ('_chrome_bridge', '_dash_bridge'):
                bridge = getattr(self, bridge_name, None)
                if bridge is not None:
                    bridge.set_nav_model(self._build_web_nav_model())
            return
        for group_key, items in NAV_MODEL:
            label = self._group_labels.get(group_key)
            if label is not None:
                label.setText(GROUP_LABELS[group_key][0 if zh else 1])
            for nav_index, name_zh, name_en, icon_role in items:
                button = self.nav_buttons[nav_index]
                if button is None:
                    continue
                if not self._nav_icon_only:
                    button.setText(name_zh if zh else name_en)
                apply_icon(button, icon_role, size=20)
        if self.nav_buttons[7] is not None and not self._nav_icon_only:
            self.nav_buttons[7].setText('设置' if zh else 'Settings')
            apply_icon(self.nav_buttons[7], 'settings', size=20)
        # 刷新 DB 子菜单文案（语言切换时）
        self._refresh_nav_texts_db()

    def _refresh_context_header(self):
        """同步 ContextHeader 的模块文案、图标与语言。"""
        if not hasattr(self, '_context_header') or self._context_header is None:
            return
        idx = getattr(self, '_current_nav_index', 0)
        name = display_name(idx, self.language)
        icon_role = icon_role_for(idx)
        self._context_header.set_language(self.language)
        self._context_header.set_context(name, icon_role)

    def _iter_created_panels(self):
        """已实例化面板（懒加载未创建的跳过）。"""
        for panel in (
            self.dashboard_panel, self.credit_panel, self.sql_panel, self.docx_panel,
            self.vin_panel, self.gateway_panel, self.ops_panel,
            self.settings_panel, self.personal_panel, self.requirement_panel,
            self.format_panel, self.interface_debug_panel, self.ops_log_panel,
            self.model_chat_panel, self.agent_workbench_panel,
        ):
            if panel is not None:
                yield panel
        data_center = getattr(self, _DATA_CENTER_ATTR, None)
        if data_center is not None:
            yield data_center
        code_merge = getattr(self, _CODE_MERGE_ATTR, None)
        if code_merge is not None:
            yield code_merge
        # 已创建的 DB 面板
        for attr in DB_ATTRS:
            panel = getattr(self, attr, None)
            if panel is not None:
                yield panel

    def _ensure_interface_debug_panel(self):
        """首次进入接口排查时再构造，节省启动内存。"""
        if self.interface_debug_panel is not None:
            return self.interface_debug_panel
        from panels.interface_debug_panel import InterfaceDebugPanel
        panel = InterfaceDebugPanel(self.language)
        panel.open_gateway.connect(self._open_gateway_from_iface)
        panel.open_format_json.connect(self._open_format_json)
        panel.open_format_xml.connect(self._open_format_xml)
        panel.record_issue_requested.connect(self._record_iface_issue_to_daily)
        self._mount_panel(11, panel)
        self.interface_debug_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_ops_log_panel(self):
        """首次进入日志排查时再构造。"""
        if self.ops_log_panel is not None:
            return self.ops_log_panel
        from panels.ops_log_panel import OpsLogPanel
        panel = OpsLogPanel(self.language)
        self._mount_panel(12, panel)
        self.ops_log_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_model_chat_panel(self):
        if self.model_chat_panel is not None:
            return self.model_chat_panel
        from panels.model_chat_panel import ModelChatPanel
        panel = ModelChatPanel(self.language)
        panel.open_model_settings.connect(self.open_model_settings)
        self._mount_panel(13, panel)
        self.model_chat_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_agent_workbench_panel(self):
        if self.agent_workbench_panel is not None:
            return self.agent_workbench_panel
        from panels.agent_workbench_panel import AgentWorkbenchPanel
        panel = AgentWorkbenchPanel(self.language)
        panel.open_model_settings.connect(self.open_model_settings)
        self._mount_panel(14, panel)
        self.agent_workbench_panel = panel
        self._apply_panel_chrome(panel)
        return panel

    def _ensure_data_center_panel(self):
        panel = getattr(self, _DATA_CENTER_ATTR, None)
        if panel is not None:
            return panel
        from panels.data_center_panel import DataCenterPanel
        panel = DataCenterPanel(self.language)
        self._mount_panel(STACK_DATA_CENTER, panel)
        setattr(self, _DATA_CENTER_ATTR, panel)
        self._apply_panel_chrome(panel)
        return panel

    def _broadcast_layout_mode(self, mode: str, low_height: bool):
        for panel in self._iter_created_panels():
            if hasattr(panel, 'apply_layout_mode'):
                try:
                    panel.apply_layout_mode(mode, low_height)
                except Exception:
                    pass

    @staticmethod
    def _stack_index_for_nav(index: int) -> int:
        """nav index → stack index。

        0–13 历史含义不变；16=聊天→13；17=Agent→14；18–23 aliases→47 Data Center。
        """
        index = canonical_nav_index(index)
        if index == 14:
            return STACK_DATA_CENTER
        if index == CODE_MERGE_NAV:
            return STACK_CODE_MERGE
        if index in (8, 9):
            return 8  # personal
        if index == 10:
            return 9  # requirement
        if index == 11:
            return 10  # format tools
        if index == 12:
            return 11  # interface debug
        if index == 13:
            return 12  # ops log inspect
        if index == 16:
            return 13  # model chat (聊天)
        if index == 17:
            return 14  # agent workbench (工作)
        if nav_is_db_slot(index):
            return STACK_DB_START + resolve_db_slot_index(index)
        return index

    @property
    def main_shell_renderer(self) -> str:
        if getattr(self, '_web_shell_enabled', False) and getattr(self, '_sidebar_stack', None) is not None:
            if self._sidebar_stack.currentIndex() == 1:
                return 'web'
        return 'native'

    @property
    def dashboard_renderer(self) -> str:
        if getattr(self, '_web_shell_enabled', False) and getattr(self, '_dash_holder', None) is not None:
            if self._dash_holder.currentIndex() == 0:
                return 'web'
        return 'native'

    def _disable_web_shell_live(self, reason='unknown'):
        """整壳回退经典 UI（幂等）：Web 侧栏→原生侧栏，Web 首页→原生首页。
        仅当前会话回退，不修改用户 settings.json。"""
        if not getattr(self, '_web_shell_enabled', False):
            return
        self._web_shell_enabled = False
        log_web_event('web_shell_fallback', reason=reason,
                      main_shell='native', dashboard='native')
        try:
            self._web_timeout_timer.stop()
        except Exception:
            pass
        try:
            zh = getattr(self, 'language', 'zh') == 'zh'
            msg = f'V2 界面加载失败 ({reason})，已回退经典界面' if zh else f'Web Shell fallback ({reason}), using legacy UI'
            self.status_bar.showMessage(msg, 8000)
        except Exception:
            pass
        if getattr(self, '_sidebar_stack', None) is not None:
            self._sidebar_stack.setCurrentIndex(0)
        holder = getattr(self, '_dash_holder', None)
        if holder is not None:
            holder.setCurrentIndex(1)
        self._resume_startup_warmup_after_web_shell()

    def _check_web_shell_ready(self):
        """统一健康判定：loadFinished(True) 与 bridge ready 双四条件全部满足才 announce 一次。"""
        if not getattr(self, '_web_shell_enabled', False):
            return
        if getattr(self, '_web_shell_ready_announced', False):
            return
        if not self._web_health.is_ready():
            return
        self._web_shell_ready_announced = True
        self._web_timeout_timer.stop()
        log_web_event('web_shell_ready',
                      loaded=sorted(self._web_health.loaded_pages),
                      bridge_ready=sorted(self._web_health.bridge_ready_pages))
        try:
            self.status_bar.showMessage('V2 界面已就绪', 3000)
        except Exception:
            pass
        self._resume_startup_warmup_after_web_shell()

    def _on_web_page_ready(self, page_name):
        """pageReady 仅代表 QWebChannel + 页面 JS 初始化完成。"""
        self._web_health.mark_bridge_ready(str(page_name))
        log_web_event('page_bridge_ready', page=str(page_name),
                      loaded=sorted(self._web_health.loaded_pages),
                      bridge_ready=sorted(self._web_health.bridge_ready_pages))
        self._check_web_shell_ready()

    def _on_web_shell_timeout(self):
        missing_load = sorted(self._web_health.missing_loaded_pages())
        missing_bridge = sorted(self._web_health.missing_bridge_pages())
        if not missing_load and not missing_bridge:
            return
        log_web_event('web_shell_timeout', missing_load=missing_load,
                      missing_bridge=missing_bridge)
        self._disable_web_shell_live(
            reason=f'timeout missing_load={missing_load} missing_bridge={missing_bridge}')

    def _on_web_load_finished(self, page_name, ok):
        if ok:
            self._web_health.mark_loaded(str(page_name), True)
            self._check_web_shell_ready()
        else:
            self._web_health.mark_failed(str(page_name), 'load_failed')
            self._disable_web_shell_live(reason=f'load_failed:{page_name}')

    def _on_web_render_terminated(self, page_name, status, exit_code):
        self._web_health.mark_failed(str(page_name), 'renderer_crashed')
        # 枚举转换绝不抛异常，保证 fallback 一定执行
        status_value = _web_shell.enum_value(status)
        code_value = _web_shell.enum_value(exit_code)
        try:
            log_web_event('web_render_crashed', page=str(page_name),
                          status=status_value, exit_code=code_value)
        finally:
            self._disable_web_shell_live(reason=f'renderer_crashed:{page_name}')

    def _open_feature_search(self):
        """标题栏搜索：列出功能并跳转，不唤起悬浮工具栏。"""
        from ui.feature_search import FeatureSearchPopup, feature_catalog

        popup = getattr(self, '_feature_search', None)
        if popup is None:
            popup = FeatureSearchPopup(self)
            popup.chosen.connect(self.navigate_to)
            self._feature_search = popup
        zh = self.language == 'zh'
        popup.set_catalog(
            feature_catalog(language=self.language, private_unlocked=bool(self._private_unlocked)),
            placeholder='搜索功能，回车打开' if zh else 'Search features, Enter to open',
        )
        anchor = getattr(self, '_quick_panel_btn', None) or self
        popup.open_under(anchor)

    def _open_quick_panel(self):
        """侧栏和托盘里的悬浮工具栏（与 Ctrl+Shift+P 同源）。"""
        try:
            if getattr(self, 'quick_panel', None) is not None:
                self.quick_panel.show_panel()
        except Exception:
            pass

    def _build_web_nav_model(self):
        """侧栏 Web 渲染数据：唯一权威 ui/navigation_model.py，JS 端不硬编码。"""
        from ui.navigation_model import build_web_nav_model_data
        return build_web_nav_model_data(
            private_unlocked=bool(getattr(self, '_private_unlocked', False)),
            current=int(getattr(self, '_current_nav_index', 0) or 0),
            language=self.language,
        )

    def _dashboard_summary_payload(self):
        """首页 Web/Native 共用 summary（失败返回可渲染默认）。"""
        try:
            from tools.dashboard_summary import build_dashboard_summary
            from ui.navigation_model import get_dashboard_quick_tools
            return build_dashboard_summary(
                language=self.language,
                username=str(self._settings.get('home_username') or 'Lihp'),
                tools=get_dashboard_quick_tools(),
            )
        except Exception:
            return {
                'username': str(self._settings.get('home_username') or 'Lihp'),
                'greeting': '下午好',
                'date_line': '本地数据已同步',
                'stats': {'req_open': 0, 'req_trend': '', 'daily_done': 0, 'daily_total': 5, 'daily_note': ''},
                'release': {
                    'version': 'RELEASE', 'total': 0, 'done': 0, 'percent': 0,
                    'days_left': None, 'date_text': '按实际上线日期归档', 'countdown_state': 'unset',
                },
                'recent': [], 'checklist': [], 'tools': [], 'monthly_release_tasks': [],
            }

    def _push_dashboard_summary(self, *args):
        """向 Web Dashboard 与原生 Dashboard 同步推送最新统计与上线数据。"""
        if self.dashboard_panel is not None:
            try:
                first_arg = args[0] if args else None
                if isinstance(first_arg, dict) and hasattr(self.dashboard_panel, 'refresh_for_requirement'):
                    self.dashboard_panel.refresh_for_requirement(first_arg)
                else:
                    self.dashboard_panel.refresh(preferred_release_month=None)
            except Exception:
                pass
        if getattr(self, '_dash_bridge', None) is not None:
            try:
                self._dash_bridge.push_summary()
            except Exception:
                pass

    def _handle_home_action(self, payload):
        """首页就地操作：台账读写交给 tools.home_actions；打开目录等宿主动作在这里做。"""
        from tools import home_actions
        if payload.get('action') == 'set_username':
            try:
                name = home_actions.normalize_username(payload.get('name'))
            except home_actions.HomeActionError as exc:
                return {'ok': False, 'error': str(exc)}
            self._settings['home_username'] = name
            try:
                self._settings = save_settings(self._settings)
            except OSError:
                return {'ok': False, 'error': '保存失败，请稍后再试'}
            self._apply_home_username(name)
            if self.settings_panel is not None and hasattr(self.settings_panel, 'home_username_edit'):
                self.settings_panel.home_username_edit.setText(name)
            return {'ok': True, 'changed': True, 'name': name}
        if payload.get('action') == 'open_dir':
            folder = home_actions.local_dir_for(str(payload.get('id') or ''))
            if not folder:
                return {'ok': False, 'error': '还没有绑定本地开发目录'}
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
            return {'ok': True}
        if payload.get('action') == 'open_daily':
            date_str = str(payload.get('date') or '').strip()
            QTimer.singleShot(0, lambda d=date_str: self._open_daily_report(d))
            return {'ok': True}
        if payload.get('action') == 'open_quick_jot':
            QTimer.singleShot(0, self.open_quick_jot)
            return {'ok': True}
        if payload.get('action') == 'open_morning_briefing':
            QTimer.singleShot(0, self.open_morning_briefing_dialog)
            return {'ok': True}
        result = home_actions.handle(payload)
        if result.get('changed'):
            # 写入后异步刷新：首页 summary 与已打开的需求管理/日报页同步，不阻塞本次返回
            changed_date = str(result.get('date') or '') if result.get('daily_changed') else ''
            QTimer.singleShot(0, lambda d=changed_date: self._after_home_action_change(daily_date=d))
        return result

    def _open_daily_report(self, date_str: str = ''):
        """首页点击某天「打开当天日报」：切到日报并直接定位到该日期。"""
        if not self._show_panel(9):
            return
        if self.personal_panel is not None:
            self.personal_panel.open_daily_report(date_str)

    def _apply_home_username(self, name: str) -> None:
        """称呼变化后同步首页问候、Web 顶栏与头像字。"""
        for bridge in (getattr(self, '_chrome_bridge', None), getattr(self, '_dash_bridge', None)):
            if bridge is not None and hasattr(bridge, 'set_username'):
                bridge.set_username(name)
        if getattr(self, 'user_chip', None) is not None:
            self.user_chip.setText(_user_initials(name))
        QTimer.singleShot(0, self._push_dashboard_summary)

    def _on_personal_reports_changed(self):
        self._push_dashboard_summary()
        self._refresh_quick_jot_surfaces()

    def _refresh_quick_jot_surfaces(self):
        popup = getattr(self, 'quick_jot_popup', None)
        if popup is not None and popup.isVisible():
            try:
                popup.jot.refresh_context()
            except Exception:
                pass
        qp = getattr(self, 'quick_panel', None)
        if qp is not None and hasattr(qp, 'refresh_jot'):
            try:
                qp.refresh_jot()
            except Exception:
                pass

    def _after_home_action_change(self, daily_date: str = ''):
        self._push_dashboard_summary()
        panel = getattr(self, 'requirement_panel', None)
        if panel is not None and hasattr(panel, 'reload_requirements'):
            try:
                panel.reload_requirements()
            except Exception:
                pass
        personal = getattr(self, 'personal_panel', None)
        daily_tab = getattr(personal, 'daily_tab', None) if personal is not None else None
        if daily_tab is not None and hasattr(daily_tab, 'reload_from_store'):
            try:
                daily_tab.reload_from_store(force_reload_date=daily_date)
            except Exception:
                pass
        self._refresh_quick_jot_surfaces()

    def _on_web_create_requirement(self):
        """Web 首页点击 '+ 新建需求'：切换到需求管理并直接弹出新增对话框。"""
        if not self._show_panel(10):
            return
        panel = self.requirement_panel
        if panel is not None:
            panel._add_requirement()

    def _on_web_open_requirement(self, req_id: str):
        """Web 首页点击需求行或查看：切换到需求管理并定位选中该需求。"""
        if not self._show_panel(10):
            return
        panel = self.requirement_panel
        if panel is not None and req_id:
            panel.focus_requirement(str(req_id))

    def _on_web_open_requirement_section(self, req_id: str, section: str) -> bool:
        """首页状态/测试点入口：校验并精确定位需求，成功后切换页面。"""
        target = _web_shell.validate_requirement_section_target(req_id, section)
        if target is None:
            return False
        valid_id, valid_section = target
        try:
            panel = self._ensure_requirement_panel()
        except Exception as exc:
            self.status_bar.showMessage(f'打开页面失败：{exc}', 5000)
            return False
        if panel is None:
            return False
        focus_fn = getattr(panel, 'focus_requirement_section', None)
        if not callable(focus_fn):
            return False
        try:
            ok = bool(focus_fn(valid_id, valid_section))
        except Exception:
            ok = False
        if not ok:
            return False
        return bool(self._show_panel(10))

    def _show_panel(self, index):
        try:
            requested_index = int(index)
        except (TypeError, ValueError):
            return False
        if requested_index == 5:
            # 加解密模块已下线隐藏，不再实例化或跳转
            if hasattr(self, 'status_bar') and self.status_bar is not None:
                self.status_bar.showMessage(
                    '加解密模块已下线隐藏' if self.language == 'zh' else 'Crypto module has been retired',
                    3000,
                )
            return False
        index = canonical_nav_index(requested_index)
        if index < 0:
            return False
        if getattr(self, '_shutting_down', False) or getattr(self, '_shutdown_finalized', False):
            return False
        # 父级导航（SQL 控制台 / 模型）：不切换页面，仅展开/折叠子菜单
        if is_parent_nav(index):
            if index == SQL_CONSOLE_NAV:
                self._toggle_sql_console()
            elif index == AI_PARENT_NAV:
                self._toggle_ai_group()
            return False
        prev = getattr(self, '_current_nav_index', None)
        if prev is not None and prev != index:
            # 离开旧页面：调用 on_panel_deactivated 清理 loading / 定时器 / 代理
            current_panel = self.stack.currentWidget()
            if current_panel is not None and hasattr(current_panel, 'on_panel_deactivated'):
                try:
                    current_panel.on_panel_deactivated()
                except Exception:
                    pass
            # 离开接口排查专项：暂停系统代理
            if prev == 12 and index != 12 and self.interface_debug_panel is not None:
                try:
                    if hasattr(self.interface_debug_panel, 'on_panel_deactivated') and self.interface_debug_panel != current_panel:
                        self.interface_debug_panel.on_panel_deactivated()
                except Exception:
                    pass
        self._current_nav_index = index
        stack_index = self._stack_index_for_nav(index)
        # 用户已点导航：立刻收起启动浮层，不要等后台预热结束
        self._user_navigated = True
        self._hide_startup_loading()
        creating = self._panel_needs_create(index)
        if creating:
            from ui.navigation_model import display_name
            name = display_name(index, self.language)
            prefix = '正在打开' if self.language == 'zh' else 'Opening '
            self._show_startup_loading(f'{prefix}{name}…' if self.language == 'zh' else f'{prefix}{name}…')
        try:
            self._ensure_panel_for_nav(index)
            if index == 14 and requested_index != 14:
                panel = getattr(self, _DATA_CENTER_ATTR, None)
                if panel is not None:
                    panel.focus_legacy_nav(requested_index)
            elif index == 1 and requested_index == 4 and self.credit_panel is not None:
                if hasattr(self.credit_panel, 'select_vin_tab'):
                    self.credit_panel.select_vin_tab()
        except Exception as exc:
            self._hide_startup_loading()
            self.status_bar.showMessage(f'打开页面失败：{exc}', 5000)
            return False
        if creating:
            self._hide_startup_loading()
        if index == 12:
            try:
                panel = self.interface_debug_panel
                if panel is not None and hasattr(panel, 'on_panel_activated'):
                    panel.on_panel_activated()
            except Exception:
                pass
        if index == 7 and self.settings_panel is not None:
            if hasattr(self.settings_panel, 'reload_reminder_from_store'):
                try:
                    self.settings_panel.reload_reminder_from_store()
                except Exception:
                    pass
        elif index == 8 and self.personal_panel is not None:
            self.personal_panel.open_learning()
        elif index == 9 and self.personal_panel is not None:
            self.personal_panel.open_daily_report()
        elif index == 10 and self.requirement_panel is not None:
            self.requirement_panel.refresh_systems()
        elif index == 16 and self.model_chat_panel is not None:
            if hasattr(self.model_chat_panel, 'refresh_llm_health_banner'):
                try:
                    self.model_chat_panel.refresh_llm_health_banner()
                except Exception:
                    pass
        elif index == 17 and self.agent_workbench_panel is not None:
            if hasattr(self.agent_workbench_panel, 'refresh_llm_health_banner'):
                try:
                    self.agent_workbench_panel.refresh_llm_health_banner()
                except Exception:
                    pass
        self.stack.setCurrentIndex(stack_index)
        if getattr(self, '_module_tabs', None) is not None:
            self._module_tabs.open_nav(index, activate=True)
        if getattr(self, '_prism_sidebar', None) is not None:
            self._prism_sidebar.set_current(index)
        if self._web_shell_enabled:
            if self._chrome_bridge is not None:
                self._chrome_bridge.push_active(index)
        # 按钮选中状态：DB 子菜单索引只点亮对应的子项，普通导航点亮对应按钮
        if getattr(self, '_prism_sidebar', None) is None:
            is_db = nav_is_db_slot(index)
            for position, button in enumerate(self.nav_buttons):
                if button is None:
                    continue
                # 父级 header 不参与选中态（SQL 控制台 header 保持未选中）
                if position == AI_PARENT_NAV:
                    continue
                button.setChecked(position == index)
        statuses_zh = {
            0: '离线工作台已就绪', 1: '个人与单位证件模拟生成', 2: 'SQL 脚本整理、回滚与验证',
            3: 'SQL 驱动接口文档更新', 4: '中国车辆 VIN 测试数据', 5: '网关国密解密 · JSON 结果',
            6: '命令库 · 只生成/复制 Linux 命令，不连服务器', 7: '界面与悬浮工具栏设置',
            8: '自我学习资料整理与全文搜索', 9: '每日日报与定时提醒', 10: '需求归档、上线台账与工具联动',
            11: 'JSON / XML / SQL / 文本辅助离线格式化',
            12: '接口排查 · 抓包中会占用系统代理，离开本页自动暂停代理',
            13: '日志排查 · SSH 会话 / 多机日志导出',
            14: '数据中心 · 连接目录与连接绑定工作区',
            16: '模型聊天 · 内网多模型连续对话',
            17: 'Agent 工作台 · 绑定项目目录执行受控任务',
        }
        statuses_en = {
            0: 'Offline workspace ready', 1: 'Personal and unit document test data',
            2: 'SQL classify, validate and export', 3: 'SQL-driven interface document updater',
            4: 'China vehicle VIN test data', 5: 'Gateway SM decrypt · JSON result',
            6: 'Command library · generate/copy only, no SSH',
            7: 'Interface and floating toolbar settings',
            8: 'Learning library and full-text search', 9: 'Daily reports and reminders',
            10: 'Requirement tracking and tool links',
            11: 'Offline JSON / XML / SQL / text helpers',
            12: 'API debug · system proxy paused when you leave this page',
            13: 'Log inspect · SSH session / multi-host export',
            14: 'Data Center · connection catalog and fixed-target workspaces',
            16: 'Model chat · intranet multi-model conversation',
            17: 'Agent workbench · bind project dir and run controlled tasks',
        }
        table = statuses_zh if self.language == 'zh' else statuses_en
        self.status_bar.showMessage(table.get(index, ''))
        self._refresh_context_header()
        return True

    def _open_format_xml(self, text: str):
        self._show_panel(11)
        try:
            if self.format_panel is not None:
                self.format_panel.open_xml(text or '')
        except Exception:
            pass

    def _open_format_json(self, text: str):
        self._show_panel(11)
        try:
            if self.format_panel is not None:
                self.format_panel.open_json(text or '')
        except Exception:
            pass

    def _open_sql_in_data_center(self, sql: str):
        snippet = str(sql or '').strip()
        if not snippet:
            return
        QApplication.clipboard().setText(snippet)
        self._show_panel(14)
        panel = getattr(self, _DATA_CENTER_ATTR, None)
        if panel is not None:
            try:
                workspace = panel._active_workspace() if hasattr(panel, '_active_workspace') else None
                host = getattr(workspace, 'host', None) if workspace is not None else None
                if host is not None and callable(getattr(host, '_new_sql_tab', None)):
                    host._new_sql_tab(snippet, title='MyBatis SQL')
                    self.status_bar.showMessage(
                        '已将拼装好的 SQL 送入数据中心新建查询页签（未自动执行，核对后点运行）'
                        if self.language == 'zh' else
                        'Opened stitched SQL in Data Center query tab',
                        5000,
                    )
                    return
            except Exception:
                pass
        self.status_bar.showMessage(
            '已切到数据中心并将 SQL 复制到剪贴板，双击左侧连接打开工作区后可直接粘贴查询'
            if self.language == 'zh' else
            'Switched to Data Center and copied SQL to clipboard',
            5000,
        )

    def _record_iface_issue_to_daily(self, jot_line: str):
        text = str(jot_line or '').strip()
        if not text:
            return
        res = self._handle_home_action({
            'action': 'add_day_note',
            'field': 'issues',
            'text': text,
        })
        if res.get('ok'):
            self.status_bar.showMessage(
                '✓ 已将该接口异常记入今日「问题与风险」（可在随手记或日报查看）'
                if self.language == 'zh' else
                '✓ Logged interface issue into today\'s Daily Report',
                4500,
            )

    def _open_gateway_from_iface(self, payload):
        """接口排查送入：支持纯文本报文，或 dict{cipher,key}。"""
        self._show_panel(5)
        try:
            if self.gateway_panel is None:
                return
            if isinstance(payload, dict):
                self.gateway_panel.set_cipher_and_key(
                    payload.get('cipher') or payload.get('body') or '',
                    payload.get('key') or payload.get('sm4_key_cipher') or '',
                )
            else:
                self.gateway_panel.set_cipher_text(str(payload or ''))
        except Exception:
            pass

    def _open_requirement_from_dashboard(self, requirement):
        self._show_panel(10)
        try:
            if self.requirement_panel is not None:
                self.requirement_panel.focus_requirement(requirement)
        except Exception:
            pass

    def _open_system_config(self):
        self._ensure_sql_panel()
        self.sql_panel.refresh_config()
        self.sql_panel.tabs.setCurrentIndex(2)
        self._show_panel(2)

    def open_model_settings(self, model_id: str = ''):
        """一键跳转到「设置 → 模型服务」，供模型聊天 / Agent 工作台 / 次级 AI 入口复用。"""
        self._show_panel(7)
        panel = self._ensure_settings_panel()
        if panel is not None and hasattr(panel, 'focus_model_section'):
            try:
                panel.focus_model_section(model_id=str(model_id or ''))
            except Exception:
                pass

    def _open_release_prep(self, requirement=None):
        self._ensure_sql_panel()
        self.sql_panel.refresh_config()
        self.sql_panel.focus_release_requirement(requirement if isinstance(requirement, dict) else None)
        self._show_panel(2)
        title = ''
        if isinstance(requirement, dict):
            title = requirement.get('title') or requirement.get('code') or ''
        if title:
            self.status_bar.showMessage(f'已进入升级准备，并勾选「{title}」', 5000)
        else:
            self.status_bar.showMessage('已进入升级准备', 3000)

    def _set_language(self, combo_index):
        self.language = 'zh' if combo_index == 0 else 'en'
        self._language_index = combo_index
        if self.language_combo.currentIndex() != combo_index:
            self.language_combo.blockSignals(True)
            self.language_combo.setCurrentIndex(combo_index)
            self.language_combo.blockSignals(False)
        self._apply_nav_texts()
        self._rebuild_user_menu()
        self._rebuild_shell_menus()
        for panel in self._iter_created_panels():
            if hasattr(panel, 'set_language'):
                panel.set_language(self.language)
            for btn in panel.findChildren(QPushButton, 'header-home-btn'):
                btn.setText('返回首页' if self.language == 'zh' else 'Home')
                btn.setToolTip('返回首页' if self.language == 'zh' else 'Return to Home')
        if self.quick_panel is not None:
            self.quick_panel.set_language(self.language)
        if self.tray_service is not None:
            try:
                self.tray_service.set_language(self.language)
            except Exception:
                pass
        self._show_panel(self._current_nav_index)

    def _apply_settings(self, settings, *, persist: bool = True):
        """Apply settings and convert post-save application errors into a receipt."""
        self._settings_apply_persisted = False
        try:
            return self._apply_settings_impl(settings, persist=persist)
        except Exception as exc:
            panel = self.settings_panel
            if self._settings_apply_persisted and persist:
                message = (
                    f'设置已写入，但界面应用失败：{exc}' if self.language == 'zh' else
                    f'Settings were written, but the UI could not apply them: {exc}'
                )
            else:
                message = (
                    f'设置未应用：{exc}' if self.language == 'zh' else
                    f'Settings were not applied: {exc}'
                )
            if panel is not None and getattr(panel, '_settings_save_in_progress', False):
                panel._set_settings_save_result(False, message)
            self.status_bar.showMessage(
                message,
                5000,
            )
            return False

    def _apply_settings_impl(self, settings, *, persist: bool = True):
        """先完整应用主题，再原子保存并分发设置，避免视觉与持久化状态分裂。"""
        merged_input = dict(self._settings or {})
        if isinstance(settings, dict):
            merged_input.update(settings)
        candidate = normalize_settings(merged_input)
        settings_save_request = bool(
            self.settings_panel is not None
            and getattr(self.settings_panel, '_settings_save_in_progress', False)
        )
        # 设置保存不得覆盖已解锁彩蛋；两边取真
        if bool(candidate.get('private_unlocked', False)) or self._private_unlocked:
            candidate['private_unlocked'] = True
        app = QApplication.instance()
        previous_settings = dict(self._settings)
        previous_font = app.font()
        font = app.font()
        font.setPointSize(max(8, int(candidate['font_size']) - 2))
        try:
            from ui.theme_manager import ThemeManager, DEFAULT_THEME_ID, resolve_theme_id
            target_theme = resolve_theme_id(candidate.get('ui_theme', DEFAULT_THEME_ID))
            target_font_size = int(candidate.get('font_size', 12))
            theme_unchanged = (
                app is not None
                and app.property('ui_theme') == target_theme
                and app.property('ui_font_size') == target_font_size
                and bool(app.styleSheet())
            )
            if not theme_unchanged:
                ThemeManager.instance().apply(
                    app,
                    target_theme,
                    font_size=target_font_size,
                )
            if app is not None and app.font().pointSize() != font.pointSize():
                app.setFont(font)
            saved = save_settings(candidate) if persist else candidate
        except Exception as exc:
            app.setFont(previous_font)
            try:
                from ui.theme_manager import ThemeManager
                ThemeManager.instance().apply(
                    app,
                    previous_settings.get('ui_theme', 'calm'),
                    font_size=previous_settings.get('font_size', 12),
                )
            except Exception:
                pass
            self.status_bar.showMessage(
                f'设置未应用：{exc}' if self.language == 'zh' else f'Settings were not applied: {exc}',
                5000,
            )
            if settings_save_request and self.settings_panel is not None:
                self.settings_panel._set_settings_save_result(False, str(exc))
            return False
        self._settings = saved
        self._settings_apply_persisted = bool(persist)
        if saved.get('home_username') != previous_settings.get('home_username'):
            self._apply_home_username(str(saved.get('home_username') or 'Lihp'))
        if self.settings_panel is not None:
            # The page owns two independent stores (daily reminders and the
            # intranet model catalog). Re-reading those stores here would
            # replace drafts that are being edited while general preferences
            # are applied. Their explicit save actions remain authoritative.
            self.settings_panel.load_values(self._settings, reload_external=False)
        if self._settings.get('private_unlocked'):
            self._private_unlocked = True
            self._apply_private_unlocked_ui(persist=False, navigate=False, status_message=False)
        self._apply_density_preferences(self._settings)
        # 导航图标与局部手工刷色随主题重新染色。
        self._apply_nav_texts()
        self._refresh_brand_icon()
        if hasattr(self, '_context_header') and self._context_header is not None:
            self._context_header.refresh_icon()
        for panel in (
            self.personal_panel, self.requirement_panel,
            self.format_panel, self.interface_debug_panel,
        ):
            if panel is None:
                continue
            if hasattr(panel, 'refresh_theme'):
                try:
                    panel.refresh_theme()
                except Exception:
                    pass
        if self.quick_panel is not None:
            self.quick_panel.apply_preferences(
                self._settings['floating_opacity'], self._settings['floating_always_on_top']
            )
            self.quick_panel.apply_shortcuts(
                self._settings.get('floating_shortcuts'),
                private_unlocked=self._private_unlocked,
            )
            self.quick_panel.refresh_brand_icons()
        self._sync_web_theme()
        if self.tray_service is not None:
            try:
                self.tray_service.refresh_icon()
            except Exception:
                pass
        if self.ops_panel is not None:
            try:
                self.ops_panel.set_copy_feedback_duration(self._settings['copy_feedback_ms'])
            except Exception:
                pass
        if self.keep_awake_service is not None:
            self.keep_awake_service.apply_preferences(
                self._settings['keep_awake_enabled'],
                self._settings['keep_awake_interval_minutes'],
            )
        wanted_index = 0 if self._settings['default_language'] == 'zh' else 1
        if self._language_index != wanted_index:
            self._set_language(wanted_index)
        if settings_save_request and self.settings_panel is not None:
            self.settings_panel._set_settings_save_result(True)
            self.status_bar.showMessage(
                '设置已保存' if self.language == 'zh' else 'Settings saved',
                3000,
            )
        self.status_bar.showMessage('设置已应用并保存' if self.language == 'zh' else 'Settings applied and saved', 3000)
        return True

    def _sync_web_theme(self):
        """向 Chrome / Dashboard Web 视图同步当前主题 Token、深浅色模式与动效契约。"""
        try:
            from ui.theme_manager import ThemeManager, theme_mode, resolve_theme_id
            from ui.motion import motion_enabled
            tm = ThemeManager.instance()
            theme_id = resolve_theme_id(tm.theme_id)
            is_dark = (theme_mode(theme_id) == 'dark')
            payload = {
                'id': theme_id,
                'is_dark': is_dark,
                'tokens': tm.palette(theme_id),
                'motion_enabled': motion_enabled(),
            }
            if getattr(self, '_chrome_bridge', None) is not None:
                self._chrome_bridge.set_theme_payload(payload)
            if getattr(self, '_dash_bridge', None) is not None:
                self._dash_bridge.set_theme_payload(payload)
        except Exception:
            pass

    def _open_floating_shortcuts_editor(self):
        from ui.floating_shortcuts_editor import open_floating_shortcuts_editor
        open_floating_shortcuts_editor(
            self,
            self._settings,
            language=self.language,
            private_unlocked=self._private_unlocked,
            on_saved=self._apply_settings,
        )

    def apply_theme(self, theme_id: str) -> bool:
        """兼容主题切换入口：由统一设置事务负责应用与保存（单一晴空棱镜模式下规范化为 calm）。"""
        from ui.theme_manager import resolve_theme_id
        settings = dict(self._settings)
        settings['ui_theme'] = resolve_theme_id(theme_id)
        return self._apply_settings(settings)

    def _reset_floating_position(self):
        if self.quick_panel is None:
            self._ensure_services()
        if self.quick_panel is not None:
            self.quick_panel.reset_position()
        self.status_bar.showMessage(
            '悬浮工具栏已重置到屏幕右侧' if self.language == 'zh' else 'Floating toolbar reset to screen right',
            3000,
        )

    def _on_layout_prefs_reset(self):
        """设置页复位分栏后，对已加载面板即时套用默认尺寸。"""
        req = getattr(self, 'requirement_panel', None)
        if req is not None and hasattr(req, 'apply_default_splitter_sizes'):
            try:
                req.apply_default_splitter_sizes()
            except Exception:
                pass
        iface = getattr(self, 'interface_debug_panel', None)
        if iface is not None and hasattr(iface, 'apply_default_splitter_sizes'):
            try:
                iface.apply_default_splitter_sizes()
            except Exception:
                pass

    def _on_connections_imported(self, changed_categories):
        """连接包导入完成后，即时刷新已加载的相关页面。"""
        cats = set(changed_categories or ())
        if 'databases' in cats:
            dc = getattr(self, _DATA_CENTER_ATTR, None)
            if dc is not None and hasattr(dc, 'refresh_catalog'):
                try:
                    dc.refresh_catalog()
                except Exception:
                    pass
        if 'ssh_servers' in cats:
            ops = getattr(self, 'ops_log_panel', None)
            if ops is not None and hasattr(ops, '_reload_servers'):
                try:
                    ops._reload_servers()
                except Exception:
                    pass
        if 'models' in cats:
            sp = getattr(self, 'settings_panel', None)
            if sp is not None and hasattr(sp, '_refresh_ai_list'):
                try:
                    sp._refresh_ai_list()
                except Exception:
                    pass
            for attr in ('model_chat_panel', 'agent_workbench_panel'):
                panel = getattr(self, attr, None)
                if panel is not None and hasattr(panel, '_reload_models'):
                    try:
                        panel._reload_models()
                    except Exception:
                        pass

    def _setup_hotkeys(self):
        from ui.hotkey_service import HotkeyService
        from tools.daily_reports import load_reminder_settings
        if self.quick_panel is None:
            # 热键回调在服务创建时再绑悬浮栏
            self.hotkey_service = HotkeyService(QApplication.instance(), self.toggle_quick_panel)
        else:
            self.hotkey_service = HotkeyService(QApplication.instance(), self.quick_panel.show_panel)
        self.hotkey_service.registration_failed.connect(
            lambda: self.status_bar.showMessage('Ctrl+Shift+P 已被其他程序占用', 5000)
        )
        self.hotkey_service.register()

        reminder_cfg = load_reminder_settings()
        jot_spec = str(reminder_cfg.get('quick_jot_hotkey') or 'Alt+Shift+D').strip()
        self.quick_jot_hotkey = HotkeyService(
            QApplication.instance(),
            self.toggle_quick_jot,
            hotkey_id=0x504A,
            spec=jot_spec,
        )
        self.quick_jot_hotkey.registration_failed.connect(
            lambda: self.status_bar.showMessage(f'随手记热键 {self.quick_jot_hotkey.spec} 已被占用，可在设置中修改', 5000)
        )
        if jot_spec:
            self.quick_jot_hotkey.register()

    def _ensure_quick_jot_popup(self):
        popup = getattr(self, 'quick_jot_popup', None)
        if popup is not None:
            return popup
        from ui.quick_jot_popup import QuickJotPopup
        popup = QuickJotPopup(
            language=self.language,
            add_note_handler=self._handle_home_action,
            delete_note_handler=self._handle_home_action,
            open_daily_handler=self._open_daily_from_popup,
            reminder_action_handler=self._handle_reminder_popup_action,
        )
        self.quick_jot_popup = popup
        return popup

    def restore_and_activate(self) -> None:
        """温和唤起主窗口到前台：保持最大化/全屏/普通尺寸原样，不误触 showNormal()。"""
        from ui.prism_window_frame import restore_window_preserving_state
        restore_window_preserving_state(self)

    def _open_daily_from_popup(self, date_str: str = '') -> None:
        self.restore_and_activate()
        self._open_daily_report(date_str)

    def open_quick_jot(self) -> None:
        if getattr(self, '_shutting_down', False):
            return
        popup = self._ensure_quick_jot_popup()
        popup.set_language(self.language)
        popup.open_focused()

    def toggle_quick_jot(self) -> None:
        if getattr(self, '_shutting_down', False):
            return
        popup = getattr(self, 'quick_jot_popup', None)
        if popup is not None and popup.isVisible():
            if getattr(popup, '_gentle_mode', False):
                popup.open_focused()
            else:
                popup.dismiss()
            return
        self.open_quick_jot()

    def _setup_daily_reminder_scheduler(self) -> None:
        if os.environ.get('QT_QPA_PLATFORM') == 'offscreen':
            return
        self._daily_reminder_timer = QTimer(self)
        self._daily_reminder_timer.setInterval(20000)
        self._daily_reminder_timer.timeout.connect(self._check_daily_reminder_tick)
        self._daily_reminder_timer.start()
        QTimer.singleShot(3500, self._check_daily_reminder_tick)

    def _check_daily_reminder_tick(self) -> None:
        if getattr(self, '_shutting_down', False):
            return
        popup = getattr(self, 'quick_jot_popup', None)
        if popup is not None and popup.isVisible():
            return
        mb_popup = getattr(self, 'morning_briefing_popup', None)
        if mb_popup is not None and mb_popup.isVisible():
            return
        from tools.daily_reports import check_due_reminder_slot, load_reminder_settings
        settings = load_reminder_settings()
        slot = check_due_reminder_slot(settings)
        if slot:
            self.open_quick_jot_reminder(slot)
            return
        try:
            from tools.morning_briefing import (
                build_morning_project_briefing,
                check_due_morning_briefing,
                load_briefing_settings,
                mark_morning_briefing_handled,
                save_briefing_settings,
            )
            b_settings = load_briefing_settings()
            if check_due_morning_briefing(b_settings):
                briefing = build_morning_project_briefing()
                if briefing.get('active_total', 0) > 0 or briefing.get('month_total', 0) > 0:
                    self.open_morning_briefing_popup()
                else:
                    save_briefing_settings(mark_morning_briefing_handled(b_settings, action='done'))
        except Exception:
            pass

    def _jump_to_requirement_from_briefing(self, req_id: str) -> None:
        if not req_id or getattr(self, '_shutting_down', False):
            return
        self.restore_and_activate()
        self._on_web_open_requirement(str(req_id))

    def _handle_morning_briefing_action(self, action: str) -> None:
        from tools.morning_briefing import (
            load_briefing_settings,
            mark_morning_briefing_handled,
            save_briefing_settings,
        )
        current = load_briefing_settings()
        updated = mark_morning_briefing_handled(current, action=action)
        save_briefing_settings(updated)
        self._sync_briefing_settings_ui()

    def _sync_briefing_settings_ui(self, _saved: dict | None = None) -> None:
        sp = getattr(self, 'settings_panel', None)
        if sp is not None and hasattr(sp, 'reload_reminder_from_store'):
            try:
                sp.reload_reminder_from_store()
            except Exception:
                pass
        self._push_dashboard_summary()

    def open_morning_briefing_popup(self) -> None:
        if getattr(self, '_shutting_down', False):
            return
        try:
            from tools.morning_briefing import (
                load_briefing_settings,
                mark_morning_briefing_handled,
                save_briefing_settings,
            )
            save_briefing_settings(mark_morning_briefing_handled(load_briefing_settings(), action='done'))
        except Exception:
            pass
        if getattr(self, 'morning_briefing_popup', None) is None:
            from ui.morning_briefing_popup import MorningBriefingPopup
            self.morning_briefing_popup = MorningBriefingPopup(
                self,
                on_action=self._handle_morning_briefing_action,
                on_open_full=self.open_morning_briefing_dialog,
                on_open_requirement=self._jump_to_requirement_from_briefing,
                on_ai_updated=self._push_dashboard_summary,
            )
        anchor = None
        qp = getattr(self, 'quick_panel', None)
        if qp is not None and qp.isVisible():
            anchor = qp.pos()
        self.morning_briefing_popup.open_gentle(anchor_pos=anchor)

    def open_morning_briefing_dialog(self) -> None:
        if getattr(self, '_shutting_down', False):
            return
        mb_popup = getattr(self, 'morning_briefing_popup', None)
        if mb_popup is not None and mb_popup.isVisible():
            mb_popup.hide()
        self.restore_and_activate()
        from ui.morning_briefing_popup import MorningBriefingDialog
        dlg = MorningBriefingDialog(
            self,
            on_open_requirement=self._jump_to_requirement_from_briefing,
            on_settings_saved=self._sync_briefing_settings_ui,
            on_ai_updated=self._push_dashboard_summary,
        )
        dlg.exec()

    def open_quick_jot_reminder(self, slot: str = 'evening') -> None:
        if getattr(self, '_shutting_down', False):
            return
        popup = self._ensure_quick_jot_popup()
        popup.set_language(self.language)
        anchor = None
        qp = getattr(self, 'quick_panel', None)
        if qp is not None and qp.isVisible():
            anchor = qp.pos()
        popup.open_gentle_reminder(slot=slot, anchor_pos=anchor)

    def _handle_reminder_popup_action(self, slot: str, action: str) -> None:
        from tools.daily_reports import (
            load_reminder_settings,
            mark_reminder_handled,
            save_reminder_settings,
        )
        current = load_reminder_settings()
        updated = mark_reminder_handled(current, slot=slot, action=action)
        normalized = save_reminder_settings(updated)
        personal = getattr(self, 'personal_panel', None)
        if personal is not None and hasattr(personal, 'reload_reminder_settings'):
            try:
                personal.reload_reminder_settings(normalized)
            except Exception:
                pass
        sp = getattr(self, 'settings_panel', None)
        if sp is not None and hasattr(sp, 'reload_reminder_from_store'):
            try:
                sp.reload_reminder_from_store()
            except Exception:
                pass

    def _on_reminder_settings_changed(self, settings: dict | None = None) -> None:
        from tools.daily_reports import load_reminder_settings
        cfg = settings if isinstance(settings, dict) else load_reminder_settings()
        jot_hk = getattr(self, 'quick_jot_hotkey', None)
        spec = str(cfg.get('quick_jot_hotkey') or '').strip()
        if jot_hk is not None:
            jot_hk.rebind(spec)
        popup = getattr(self, 'quick_jot_popup', None)
        if popup is not None:
            popup.set_hotkey_hint(spec)

    def _setup_clock(self):
        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._update_clock)
        self._clock_timer.start(1000)
        self._update_clock()

    def _update_clock(self):
        self.clock_label.setText(datetime.datetime.now().strftime('%Y-%m-%d  %H:%M:%S'))

    def open_ticket_submit(self, compact=False):
        from panels.ticket_submit_dialog import open_ticket_submit_dialog
        from tools.requirements import load_requirements
        selected = []
        if self.requirement_panel is not None:
            try:
                from tools.requirements import requirement_identity
                selected = [
                    requirement_identity(item)
                    for item in self.requirement_panel._selected_requirements()
                    if requirement_identity(item)
                ]
            except Exception:
                selected = []
        open_ticket_submit_dialog(
            load_requirements(),
            selected_ids=selected,
            parent=self if not compact else self.quick_panel,
            compact=bool(compact),
        )

    def toggle_quick_panel(self):
        if self.quick_panel is None:
            self._ensure_services()
        if self.quick_panel is not None:
            self.quick_panel.show_panel()

    def navigate_to(self, index):
        self._show_panel(index)

    def _apply_private_unlocked_ui(self, *, persist=False, navigate=False, status_message=False):
        """展示自我学习导航；可选写入 data 持久化，升级重开后仍可见。"""
        self._private_unlocked = True
        self._settings['private_unlocked'] = True
        if getattr(self, '_prism_sidebar', None) is not None:
            self._prism_sidebar.set_nav_model(self._build_web_nav_model())
            self._sync_prism_sidebar_index()
            self._prism_sidebar.set_current(self._current_nav_index)
        elif self.nav_buttons[8] is not None:
            self.nav_buttons[8].show()
        personal_label = self._group_labels.get('personal')
        if personal_label is not None and not self._nav_icon_only:
            personal_label.show()
        for bridge_name in ('_chrome_bridge', '_dash_bridge'):
            bridge = getattr(self, bridge_name, None)
            if bridge is not None:
                bridge.set_nav_model(self._build_web_nav_model())
        if hasattr(self, 'quick_panel') and self.quick_panel is not None:
            self.quick_panel.set_private_unlocked(True)
        if persist:
            save_settings(self._settings)
        if status_message and hasattr(self, 'status_bar'):
            self.status_bar.showMessage('彩蛋已解锁：自我学习已开启（下次启动仍会显示）', 7000)
        if navigate:
            self._show_panel(8)

    def _unlock_private_tools(self):
        if self._private_unlocked:
            # 已解锁：确保导航可见（例如布局切换后）
            self._apply_private_unlocked_ui(persist=False, navigate=False, status_message=False)
            return True
        key, accepted = QInputDialog.getText(
            self, f'{APP_NAME} 彩蛋', '请输入私人功能密钥：', QLineEdit.EchoMode.Password
        )
        if not accepted:
            return False
        if key != 'Lihp':
            from ui.confirm_dialog import show_warning
            show_warning(self, f'{APP_NAME} 彩蛋', '密钥不正确。')
            return False
        self._apply_private_unlocked_ui(persist=True, navigate=True, status_message=True)
        if getattr(self, '_user_menu', None) is not None:
            self._rebuild_user_menu()
        return True

    def _show_private_notification(self, title, message):
        if self.tray_service is None:
            self._ensure_services()
        if self.tray_service is not None:
            self.tray_service.show_message(title, message)

    def _receive_requirement_sql(self, title, sql):
        self._ensure_sql_panel()
        current = None
        if self.requirement_panel is not None:
            current = getattr(self.requirement_panel, '_current', None)
        landed = self.sql_panel.receive_from_requirement(title, sql, current)
        self._show_panel(2)
        if landed == 'sql':
            self.status_bar.showMessage(f'已把“{title}”的 SQL 送到发版联动整理页', 5000)
        else:
            self.status_bar.showMessage(f'“{title}”还没有 SQL，已在升级准备中勾选该条', 5000)

    def _receive_requirement_docx(self, title, sql):
        self._ensure_docx_panel()
        current = self.docx_panel.sql_editor.toPlainText().strip()
        block = f'-- 来源需求：{title}\n{sql}'
        self.docx_panel.sql_editor.setPlainText('\n\n'.join(part for part in (current, block) if part))
        self._show_panel(3)
        self.status_bar.showMessage(f'已把“{title}”的结构 SQL 发送到接口文档更新', 5000)

    def _add_requirement_to_daily(self, requirement):
        self._ensure_personal_panel()
        self.personal_panel.add_requirement_to_daily(requirement)
        self._show_panel(9)

    def _record_success(self):
        self._completed_tasks += 1
        if self._completed_tasks % 7 == 0:
            message = (
                '数据库没有情绪，但今天它选择配合。' if self.language == 'zh'
                else 'Databases have no feelings, but today this one chose cooperation.'
            )
            self.status_bar.showMessage(message, 7000)

    def eventFilter(self, watched, event):
        if watched is self.version_label and event.type() == QEvent.Type.MouseButtonDblClick:
            self._unlock_private_tools()
            return True
        if watched is self.clock_label and event.type() == QEvent.Type.MouseButtonDblClick:
            self.status_bar.showMessage(
                '这不是摸鱼，是在等待进度条完成它的艺术表演。' if self.language == 'zh'
                else 'Not procrastination—just letting the progress bar finish its performance art.',
                7000,
            )
        return super().eventFilter(watched, event)

    def closeEvent(self, event):
        if self._shutting_down or self._manual_shutdown_pending or self._agent_shutdown_pending:
            self._shutdown(event)
            return
        action = 'exit' if self._force_exit else self._settings['close_default_action']
        if not self._force_exit and self._settings['close_ask_each_time']:
            result = self._ask_close_action()
            if result is None:
                event.ignore()
                return
            action, dont_ask = result
            if dont_ask and action in ('minimize', 'exit'):
                self._settings['close_ask_each_time'] = False
                self._settings['close_default_action'] = action
                self._settings = save_settings(self._settings)
                if self.settings_panel is not None:
                    self.settings_panel.load_values(self._settings)
        if action != 'exit':
            event.ignore()
            if action == 'minimize':
                self.hide()
            return
        self._shutdown(event)

    def _ask_close_action(self):
        return ask_close_action(
            self,
            language=self.language,
            default_action=self._settings.get('close_default_action', 'minimize'),
        )

    def exit_application(self):
        self._force_exit = True
        self.close()

    def _confirm_agent_exit(self):
        panel = self.agent_workbench_panel
        if panel is None:
            return True
        self._checking_agent_exit = True
        try:
            approved = panel.confirm_pending_exit(self._approved_agent_discards)
        finally:
            self._checking_agent_exit = False
        if approved is not None:
            self._approved_agent_discards = approved
            return True
        self._reset_manual_shutdown_attempt()
        self.restore_and_activate()
        self.navigate_to(AI_WORKBENCH_NAV)
        return False

    def _shutdown(self, event):
        if self._shutdown_finalized:
            event.accept()
            return
        if self._checking_agent_exit or (not self._shutting_down and not self._confirm_agent_exit()):
            event.ignore()
            return
        self._shutting_down = True
        self._dismiss_startup_veil_now()
        if not self._manual_shutdown_done:
            outcome = self._advance_manual_shutdown()
            if outcome != 'ready':
                event.ignore()
                if outcome == 'pending':
                    self._show_manual_shutdown_wait_status()
                    self._schedule_manual_shutdown_poll()
                return
            self._manual_shutdown_done = True
        if not self._workbench_shutdown_done and not self._workbench_shutdown_pending:
            # Manual transaction prompts can deliver new Agent results. Recheck before
            # irreversible DB cleanup, then prevent new submissions while it drains.
            if not self._confirm_agent_exit():
                event.ignore()
                return
            if self.agent_workbench_panel is not None:
                self._request_agent_panel_cleanup(workbench_only=True)
        if not self._workbench_shutdown_done and not self._request_workbench_panel_cleanup():
            self._workbench_shutdown_pending = True
            event.ignore()
            status_bar = getattr(self, 'status_bar', None)
            if status_bar is not None:
                status_bar.showMessage(
                    '正在等待数据库工作台任务安全结束…'
                    if getattr(self, 'language', 'zh') == 'zh' else
                    'Waiting for database workbench tasks to finish safely…'
                )
            self._schedule_workbench_shutdown_poll()
            return
        self._workbench_shutdown_done = True
        self._workbench_shutdown_pending = False
        if not self._agent_cleanup_done and not self._request_agent_panel_cleanup():
            self._agent_shutdown_pending = True
            event.ignore()
            status_bar = getattr(self, 'status_bar', None)
            if status_bar is not None:
                message = (
                    ('停止 Agent 时遇到问题，正在重试…' if getattr(self, 'language', 'zh') == 'zh'
                     else 'Agent stop encountered an issue; retrying…')
                    if self._agent_shutdown_error else
                    ('正在安全停止 Agent 任务…' if getattr(self, 'language', 'zh') == 'zh'
                     else 'Waiting for Agent tasks to stop safely…')
                )
                status_bar.showMessage(message)
            self._schedule_agent_shutdown_poll()
            return
        self._agent_cleanup_done = True
        self._agent_shutdown_pending = False
        self._shutdown_finalized = True
        if self.hotkey_service:
            self.hotkey_service.unregister()
        jot_hotkey = getattr(self, 'quick_jot_hotkey', None)
        if jot_hotkey is not None:
            jot_hotkey.unregister()
        rem_timer = getattr(self, '_daily_reminder_timer', None)
        if rem_timer is not None:
            rem_timer.stop()
        jot_popup = getattr(self, 'quick_jot_popup', None)
        if jot_popup is not None:
            try:
                jot_popup.close()
                jot_popup.deleteLater()
            except Exception:
                pass
        mb_popup = getattr(self, 'morning_briefing_popup', None)
        if mb_popup is not None:
            try:
                mb_popup.close()
                mb_popup.deleteLater()
            except Exception:
                pass
        keep_awake_service = getattr(self, 'keep_awake_service', None)
        if keep_awake_service:
            keep_awake_service.stop()
        # 接口排查：停止 CDP/IE 代理、恢复系统代理、清空内存报文（未打开过则无需）
        try:
            panel = getattr(self, 'interface_debug_panel', None)
            if panel is not None and hasattr(panel, 'shutdown_cleanup'):
                panel.shutdown_cleanup()
        except Exception:
            pass
        if self.quick_panel is not None:
            qp = self.quick_panel
            shutdown = getattr(qp, 'shutdown', None)
            try:
                if callable(shutdown):
                    shutdown()
                else:
                    qp.close()
            except Exception:
                try:
                    qp.close()
                except Exception:
                    pass
        if self.tray_service is not None:
            self.tray_service.hide()
        event.accept()
        QApplication.instance().quit()

    @staticmethod
    def _manual_status_value(status):
        value = getattr(status, 'value', status)
        return str(value or '').strip().casefold()

    def _manual_panel_refs(self):
        """Return only already-created manual-session owners, without ensuring panels."""
        panels = []
        seen = set()
        for attr in ('sql_panel',) + DB_ATTRS + (_DATA_CENTER_ATTR,):
            panel = getattr(self, attr, None)
            if panel is None or id(panel) in seen:
                continue
            if not callable(getattr(panel, 'manual_shutdown_cleanup', None)) and not callable(
                getattr(panel, 'manual_shutdown_snapshot', None)
            ):
                continue
            seen.add(id(panel))
            panels.append((attr, panel))
        return panels

    def _workbench_panel_refs(self):
        panels = []
        seen = set()
        for attr in ('sql_panel',) + DB_ATTRS + (_DATA_CENTER_ATTR,):
            panel = getattr(self, attr, None)
            if panel is None or id(panel) in seen:
                continue
            has_cleanup = callable(getattr(panel, 'workbench_shutdown_cleanup', None))
            has_legacy_worker = any(getattr(panel, name, None) is not None for name in (
                '_worker', '_bg_worker', '_ai_worker',
            ))
            if not has_cleanup and not has_legacy_worker:
                continue
            seen.add(id(panel))
            panels.append((attr, panel))
        return panels

    def _has_live_workbench_worker(self, panel):
        """Poll legacy owner references without waiting or terminating them."""
        for name in ('_worker', '_bg_worker', '_ai_worker'):
            worker = getattr(panel, name, None)
            is_running = getattr(worker, 'isRunning', None) if worker is not None else None
            if not callable(is_running):
                continue
            try:
                if is_running():
                    return True
            except Exception:
                return True
        return False

    def _request_workbench_panel_cleanup(self):
        complete = True
        first_error = ''
        for attr, panel in self._workbench_panel_refs():
            cleanup = getattr(panel, 'workbench_shutdown_cleanup', None)
            try:
                current = bool(cleanup()) if callable(cleanup) else True
                current = current and not self._has_live_workbench_worker(panel)
                complete = current and complete
            except Exception as exc:
                complete = False
                if not first_error:
                    first_error = f'{attr}: {exc.__class__.__name__}'
        if complete:
            try:
                from ui.data_center.query_history_service import (
                    application_history_cleanup_error_code,
                    drain_existing_application_history_service,
                )

                complete = bool(drain_existing_application_history_service())
                if not complete and not first_error:
                    code = application_history_cleanup_error_code()
                    if code:
                        first_error = f'history: {code}'
            except Exception as exc:
                complete = False
                if not first_error:
                    first_error = f'history: {exc.__class__.__name__}'
        self._workbench_shutdown_error = first_error
        return complete

    def _schedule_workbench_shutdown_poll(self):
        if self._workbench_shutdown_timer_scheduled or self._shutdown_finalized:
            return
        self._workbench_shutdown_timer_scheduled = True
        QTimer.singleShot(100, self._poll_workbench_panel_cleanup)

    def _poll_workbench_panel_cleanup(self):
        self._workbench_shutdown_timer_scheduled = False
        if not self._workbench_shutdown_pending or self._shutdown_finalized:
            return
        if self._request_workbench_panel_cleanup():
            self._workbench_shutdown_done = True
            self._workbench_shutdown_pending = False
            status_bar = getattr(self, 'status_bar', None)
            if status_bar is not None:
                status_bar.clearMessage()
            QTimer.singleShot(0, self.close)
            return
        self._schedule_workbench_shutdown_poll()

    def _collect_manual_shutdown_state(self):
        entries = []
        try:
            for attr, panel in self._manual_panel_refs():
                snapshot_method = getattr(panel, 'manual_shutdown_snapshot', None)
                snapshot = snapshot_method() if callable(snapshot_method) else None
                cleanup = getattr(panel, 'manual_shutdown_cleanup', None)
                status = cleanup(None) if callable(cleanup) else 'ready'
                entries.append((attr, panel, snapshot, status))
        except Exception as exc:
            self._manual_shutdown_error = f'{attr}: {exc.__class__.__name__}'
            return entries, 'error'
        return entries, self._aggregate_manual_status(entries)

    @classmethod
    def _aggregate_manual_status(cls, entries):
        values = [cls._manual_status_value(entry[3]) for entry in entries]
        if not values:
            return 'ready'
        if any(value == 'pending' for value in values):
            return 'pending'
        if any(value == 'decision_required' for value in values):
            return 'decision_required'
        if any(value == 'cancelled' for value in values):
            return 'cancelled'
        if all(value == 'ready' for value in values):
            return 'ready'
        if any(value == 'ready_to_close' for value in values) and all(
            value in {'ready', 'ready_to_close'} for value in values
        ):
            return 'ready_to_close'
        return 'error'

    @classmethod
    def _manual_snapshot_signature(cls, entries):
        result = []
        for attr, _panel, snapshot, _status in entries:
            if snapshot is None:
                result.append((attr, None))
                continue
            sessions = []
            for session in tuple(getattr(snapshot, 'sessions', ()) or ()):
                state = getattr(session, 'state', '')
                state = getattr(state, 'value', state)
                sessions.append((
                    str(getattr(session, 'tab_id', '')),
                    int(getattr(session, 'generation', 0) or 0),
                    str(state or '').casefold(),
                    bool(getattr(session, 'busy', False)),
                    bool(getattr(session, 'cleanup_complete', False)),
                    max(0, int(getattr(session, 'pending_local_changes', 0) or 0)),
                    str(getattr(session, 'owner_kind', 'manual') or 'manual').casefold(),
                    str(getattr(session, 'parent_sql_tab_id', '') or ''),
                    int(getattr(session, 'parent_sql_generation', 0) or 0),
                ))
            result.append((attr, tuple(sorted(sessions)), bool(getattr(snapshot, 'can_commit', False))))
        return tuple(result)

    @classmethod
    def _manual_can_commit(cls, entries):
        for _attr, _panel, snapshot, status in entries:
            status_value = cls._manual_status_value(status)
            if snapshot is None:
                if status_value == 'decision_required':
                    return False
                continue
            if not bool(getattr(snapshot, 'can_commit', False)):
                return False
        return True

    @classmethod
    def _manual_summary(cls, entries, language):
        counts = {'dirty': 0, 'unknown': 0, 'unknown_import': 0, 'busy': 0, 'local': 0}
        for _attr, _panel, snapshot, _status in entries:
            if snapshot is None:
                continue
            for session in tuple(getattr(snapshot, 'sessions', ()) or ()):
                if bool(getattr(session, 'cleanup_complete', False)):
                    continue
                state = getattr(session, 'state', '')
                state = str(getattr(state, 'value', state) or '').casefold()
                if state == 'dirty':
                    counts['dirty'] += 1
                elif state == 'unknown':
                    counts['unknown'] += 1
                    if str(getattr(session, 'owner_kind', 'manual') or 'manual').casefold() == 'import':
                        counts['unknown_import'] += 1
                if bool(getattr(session, 'busy', False)):
                    counts['busy'] += 1
                counts['local'] += max(0, int(getattr(session, 'pending_local_changes', 0) or 0))
        zh = str(language or 'zh').casefold().startswith('zh')
        if zh:
            summary = f"{counts['dirty']} 个未提交会话，{counts['unknown']} 个结果未知，{counts['busy']} 个仍在执行。"
            if counts['local']:
                summary += f"\n另有 {counts['local']} 项表格编辑仅在本地，尚未写入数据库；不会自动应用，因此不能提交。"
            caution = (
                '导入结果未知时只能确认未知并释放连接；这不会发送新的回滚请求，也不证明写入已撤销。'
                if counts['unknown_import'] else '未知结果的回滚或释放不证明写入已撤销。'
            )
        else:
            summary = f"{counts['dirty']} uncommitted session(s), {counts['unknown']} unknown outcome(s), {counts['busy']} still busy."
            if counts['local']:
                summary += f"\n{counts['local']} table edit(s) are local and unsaved; they will not be applied automatically and block commit."
            caution = (
                'An UNKNOWN import is acknowledged and released; this sends no additional rollback and does not prove the write was undone.'
                if counts['unknown_import'] else 'Rollback or release does not prove that an unknown write was undone.'
            )
        if counts['dirty'] == counts['unknown'] == counts['busy'] == counts['local'] == 0:
            summary = (
                '手动会话状态需要重新检查。' if zh else
                'Manual session state needs another review.'
            )
        return f'{summary}\n{caution}'

    def _ask_manual_shutdown_decision(self, entries):
        zh = str(getattr(self, 'language', 'zh')).casefold().startswith('zh')
        dialog = QDialog(self)
        dialog.setObjectName('manual-shutdown-decision-dialog')
        dialog.setWindowTitle('关闭手动会话' if zh else 'Close manual sessions')
        dialog.setModal(True)
        dialog.setMinimumWidth(390)
        dialog.setMaximumWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        label = QLabel(self._manual_summary(entries, self.language), dialog)
        label.setObjectName('manual-shutdown-decision-summary')
        label.setWordWrap(True)
        layout.addWidget(label)
        button_stack = QVBoxLayout()
        button_stack.setSpacing(8)
        decision_buttons = QVBoxLayout()
        decision_buttons.setSpacing(8)
        cancel_buttons = QHBoxLayout()
        commit_text = '提交并退出' if zh else 'Commit and exit'
        unknown_import = any(
            str(getattr(session, 'state', '') or '').casefold() == 'unknown'
            and str(getattr(session, 'owner_kind', 'manual') or 'manual').casefold() == 'import'
            and not bool(getattr(session, 'cleanup_complete', False))
            for _attr, _panel, snapshot, _status in entries
            for session in tuple(getattr(snapshot, 'sessions', ()) or ())
        )
        rollback_text = (
            ('回滚／确认未知' if zh else 'Roll back / acknowledge')
            if unknown_import else ('回滚并退出' if zh else 'Roll back and exit')
        )
        cancel_text = '取消退出' if zh else 'Cancel exit'
        commit = QPushButton(commit_text, dialog)
        rollback = QPushButton(rollback_text, dialog)
        cancel = QPushButton(cancel_text, dialog)
        commit.setObjectName('manual-shutdown-commit')
        rollback.setObjectName('manual-shutdown-rollback')
        cancel.setObjectName('manual-shutdown-cancel')
        if unknown_import:
            rollback.setToolTip(
                '对可回滚会话请求回滚；对结果未知的导入只确认未知并释放连接，不会再发送回滚，也不证明写入已撤销。'
                if zh else
                'Rollback applies to reversible sessions. An UNKNOWN import is only acknowledged and released; no additional rollback is sent and the write is not confirmed undone.'
            )
        commit.setEnabled(self._manual_can_commit(entries))
        cancel.setDefault(True)
        cancel.setAutoDefault(True)
        cancel.setToolTip(
            '取消并保留当前会话；按 Esc 也会取消。' if zh else
            'Cancel and keep the current sessions; Esc also cancels.'
        )
        decision = {'action': None}
        commit.clicked.connect(lambda: (decision.__setitem__('action', 'commit'), dialog.accept()))
        rollback.clicked.connect(lambda: (decision.__setitem__('action', 'rollback'), dialog.accept()))
        cancel.clicked.connect(dialog.reject)
        decision_buttons.addWidget(commit)
        decision_buttons.addWidget(rollback)
        cancel_buttons.addStretch(1)
        cancel_buttons.addWidget(cancel)
        button_stack.addLayout(decision_buttons)
        button_stack.addLayout(cancel_buttons)
        layout.addLayout(button_stack)
        dialog.adjustSize()
        cancel.setFocus(Qt.FocusReason.OtherFocusReason)
        dialog.exec()
        return decision['action']

    def _set_manual_shutdown_gate(self, panels, enabled):
        changed = []
        try:
            for attr, panel in panels:
                gate = getattr(panel, 'manual_shutdown_gate', None)
                if not callable(gate):
                    if enabled:
                        raise RuntimeError(f'{attr} does not expose manual shutdown gate')
                    continue
                if gate(bool(enabled)) is False:
                    raise RuntimeError(f'{attr} rejected manual shutdown gate')
                if enabled:
                    changed.append((attr, panel))
        except Exception as exc:
            self._manual_shutdown_error = f'{attr}: {exc.__class__.__name__}'
            for _name, panel in reversed(changed):
                try:
                    panel.manual_shutdown_gate(False)
                except Exception:
                    pass
            return False
        self._manual_gated_panels = changed if enabled else []
        self._manual_shutdown_gate_active = bool(enabled and changed)
        return True

    def _release_manual_shutdown_gate(self):
        panels = tuple(getattr(self, '_manual_gated_panels', ()))
        self._manual_gated_panels = []
        self._manual_shutdown_gate_active = False
        for _attr, panel in reversed(panels):
            try:
                gate = getattr(panel, 'manual_shutdown_gate', None)
                if callable(gate):
                    gate(False)
            except Exception as exc:
                self._manual_shutdown_error = f'manual_shutdown_gate: {exc.__class__.__name__}'

    def _reset_manual_shutdown_attempt(self, message=''):
        self._release_manual_shutdown_gate()
        self._manual_shutdown_pending = False
        self._manual_shutdown_done = False
        self._manual_shutdown_timer_scheduled = False
        self._manual_shutdown_stage = ''
        self._manual_shutdown_action = ''
        self._manual_shutdown_baseline = None
        self._shutting_down = False
        if getattr(self, '_startup_paused_for_exit', False):
            self._startup_paused_for_exit = False
            QTimer.singleShot(0, self._startup_tick)
        self._force_exit = False
        self._approved_agent_discards = frozenset()
        self._agent_shutdown_pending = False
        self._agent_cleanup_done = False
        self._workbench_shutdown_pending = False
        self._workbench_shutdown_done = False
        self._workbench_shutdown_timer_scheduled = False
        status_bar = getattr(self, 'status_bar', None)
        if status_bar is not None:
            if message:
                status_bar.showMessage(message, 8000)
            else:
                status_bar.clearMessage()

    def _advance_manual_shutdown(self):
        stage = getattr(self, '_manual_shutdown_stage', '')
        if stage == 'action':
            entries, outcome = self._collect_manual_shutdown_state()
            if outcome == 'ready':
                self._manual_shutdown_pending = False
                self._manual_shutdown_stage = ''
                self._manual_shutdown_action = ''
                self._manual_shutdown_baseline = None
                return 'ready'
            if outcome == 'pending':
                self._manual_shutdown_pending = True
                return 'pending'
            message = (
                '手动会话关闭未能完成；会话仍保留，请检查状态后重试。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Manual sessions could not be closed; they remain available. Review their state and retry.'
            )
            self._reset_manual_shutdown_attempt(message)
            return 'aborted'

        entries, outcome = self._collect_manual_shutdown_state()
        if outcome == 'error':
            message = (
                '无法检查手动会话；未开始关闭。请检查状态后重试。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Manual sessions could not be checked; no close action was started. Review and retry.'
            )
            self._reset_manual_shutdown_attempt(message)
            return 'aborted'
        if outcome == 'pending':
            self._manual_shutdown_pending = True
            self._manual_shutdown_stage = 'preflight'
            return 'pending'
        if outcome == 'cancelled':
            self._reset_manual_shutdown_attempt()
            return 'aborted'
        if outcome == 'ready':
            sealed = self._seal_manual_shutdown_state(entries)
            if sealed != 'ready':
                return sealed
            self._manual_shutdown_pending = False
            self._manual_shutdown_stage = ''
            return 'ready'

        action = 'close'
        if outcome == 'decision_required':
            action = self._ask_manual_shutdown_decision(entries)
            if action is None:
                self._reset_manual_shutdown_attempt(
                    '已取消退出；手动会话与 Agent 保持打开。'
                    if getattr(self, 'language', 'zh') == 'zh' else
                    'Exit cancelled; manual sessions and Agents remain open.'
                )
                return 'aborted'
        return self._start_manual_shutdown_action(action, entries)

    def _seal_manual_shutdown_state(self, entries):
        """Gate future manual work even when no owner currently needs closing."""
        panels = [(entry[0], entry[1]) for entry in entries]
        baseline = self._manual_snapshot_signature(entries)
        if not panels:
            return 'ready'
        if not self._set_manual_shutdown_gate(panels, True):
            self._reset_manual_shutdown_attempt(
                '无法暂停新建手动会话；退出已取消。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Could not pause new manual sessions; exit cancelled.'
            )
            return 'aborted'
        fresh, outcome = self._collect_manual_shutdown_state()
        if outcome != 'ready' or self._manual_snapshot_signature(fresh) != baseline:
            self._reset_manual_shutdown_attempt(
                '手动会话状态已变化；退出已取消，请重新检查。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Manual session state changed; exit cancelled. Review and retry.'
            )
            return 'aborted'
        return 'ready'

    def _start_manual_shutdown_action(self, action, baseline_entries):
        panels = [(entry[0], entry[1]) for entry in baseline_entries]
        baseline = self._manual_snapshot_signature(baseline_entries)
        if not self._set_manual_shutdown_gate(panels, True):
            self._reset_manual_shutdown_attempt(
                '无法暂停新建手动会话；退出已取消。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Could not pause new manual sessions; exit cancelled.'
            )
            return 'aborted'
        entries, outcome = self._collect_manual_shutdown_state()
        changed = self._manual_snapshot_signature(entries) != baseline
        if outcome in {'error', 'pending', 'cancelled'} or changed:
            self._reset_manual_shutdown_attempt(
                '手动会话状态已变化；未开始关闭，请重新退出并确认。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Manual session state changed; no close action started. Review and retry exit.'
            )
            return 'aborted'
        if action == 'commit' and not self._manual_can_commit(entries):
            self._reset_manual_shutdown_attempt(
                '至少一个会话结果未知或仍在执行，已阻止提交。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Commit was blocked because at least one session is UNKNOWN or busy.'
            )
            return 'aborted'
        if action == 'close' and outcome == 'decision_required':
            self._reset_manual_shutdown_attempt(
                '发现未解决事务；未开始关闭，请重新退出并选择操作。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'An unresolved transaction was found; no close action started. Review and retry exit.'
            )
            return 'aborted'
        if action == 'close' and outcome != 'ready_to_close':
            self._reset_manual_shutdown_attempt(
                '手动会话状态已变化；退出已取消，请重新检查。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Manual session state changed; exit cancelled. Review and retry.'
            )
            return 'aborted'
        if action in {'commit', 'rollback'} and outcome != 'decision_required':
            self._reset_manual_shutdown_attempt(
                '事务状态已变化；未开始提交或回滚，请重新检查。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Transaction state changed; no commit or rollback started. Review and retry.'
            )
            return 'aborted'
        if action not in {'close', 'commit', 'rollback'}:
            self._reset_manual_shutdown_attempt()
            return 'aborted'

        self._manual_shutdown_action = action
        self._manual_shutdown_baseline = baseline
        self._manual_shutdown_stage = 'action'
        self._manual_shutdown_pending = True
        action_statuses = []
        action_error = False
        try:
            for _attr, panel in panels:
                cleanup = getattr(panel, 'manual_shutdown_cleanup', None)
                if callable(cleanup):
                    action_statuses.append(
                        self._manual_status_value(cleanup(action))
                    )
        except Exception as exc:
            self._manual_shutdown_error = f'{_attr}: {exc.__class__.__name__}'
            action_error = True

        accepted_statuses = {'ready', 'ready_to_close', 'pending'}
        invalid_status = next(
            (status for status in action_statuses if status not in accepted_statuses),
            None,
        )
        if invalid_status is not None:
            self._manual_shutdown_error = 'manual shutdown action returned an invalid status'
            self._reset_manual_shutdown_attempt(
                '手动会话状态发生变化；退出已取消，请检查仍打开的会话。'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Manual session state changed; exit cancelled. Review sessions that remain open.'
            )
            return 'aborted'
        if not action_error and all(status == 'ready' for status in action_statuses):
            self._manual_shutdown_pending = False
            self._manual_shutdown_stage = ''
            self._manual_shutdown_action = ''
            self._manual_shutdown_baseline = None
            return 'ready'
        if action_error or any(status in {'pending', 'ready_to_close'} for status in action_statuses):
            return 'pending'
        self._reset_manual_shutdown_attempt(
            '手动会话状态发生变化；退出已取消，请检查仍打开的会话。'
            if getattr(self, 'language', 'zh') == 'zh' else
            'Manual session state changed; exit cancelled. Review sessions that remain open.'
        )
        return 'aborted'

    def _show_manual_shutdown_wait_status(self):
        status_bar = getattr(self, 'status_bar', None)
        if status_bar is None:
            return
        message = (
            '正在等待手动会话完成安全关闭…' if getattr(self, 'language', 'zh') == 'zh' else
            'Waiting for manual sessions to close safely…'
        )
        status_bar.showMessage(message)

    def _schedule_manual_shutdown_poll(self):
        if getattr(self, '_manual_shutdown_timer_scheduled', False) or getattr(self, '_shutdown_finalized', False):
            return
        self._manual_shutdown_timer_scheduled = True
        QTimer.singleShot(100, self._poll_manual_shutdown_cleanup)

    def _poll_manual_shutdown_cleanup(self):
        self._manual_shutdown_timer_scheduled = False
        if not getattr(self, '_manual_shutdown_pending', False) or getattr(self, '_shutdown_finalized', False):
            return
        outcome = self._advance_manual_shutdown()
        if outcome == 'ready':
            self._manual_shutdown_pending = False
            self._manual_shutdown_done = True
            status_bar = getattr(self, 'status_bar', None)
            if status_bar is not None:
                status_bar.clearMessage()
            QTimer.singleShot(0, self.close)
            return
        if outcome == 'pending':
            self._show_manual_shutdown_wait_status()
            self._schedule_manual_shutdown_poll()

    def _request_agent_panel_cleanup(self, *, workbench_only=False) -> bool:
        """Cancel agents on already-created panels and report whether every thread ended."""
        complete = True
        first_error = ''
        attrs = ('agent_workbench_panel',)
        if not workbench_only:
            attrs += ('model_chat_panel', 'interface_debug_panel', 'ops_log_panel',
                      _DATA_CENTER_ATTR, _CODE_MERGE_ATTR) + DB_ATTRS
        for attr in attrs:
            panel = getattr(self, attr, None)
            if panel is None:
                continue
            cleanup = getattr(panel, 'agent_shutdown_cleanup', None)
            if not callable(cleanup):
                continue
            try:
                complete = bool(cleanup()) and complete
            except Exception as exc:
                complete = False
                if not first_error:
                    first_error = f'{attr}: {exc.__class__.__name__}'
        self._agent_shutdown_error = first_error
        return complete

    def _schedule_agent_shutdown_poll(self):
        if self._agent_shutdown_timer_scheduled or self._shutdown_finalized:
            return
        self._agent_shutdown_timer_scheduled = True
        QTimer.singleShot(100, self._poll_agent_panel_cleanup)

    def _poll_agent_panel_cleanup(self):
        self._agent_shutdown_timer_scheduled = False
        if not self._agent_shutdown_pending or self._shutdown_finalized:
            return
        if self._request_agent_panel_cleanup():
            self._agent_cleanup_done = True
            self._agent_shutdown_pending = False
            self._agent_shutdown_error = ''
            status_bar = getattr(self, 'status_bar', None)
            if status_bar is not None:
                status_bar.clearMessage()
            QTimer.singleShot(0, self.close)
            return
        status_bar = getattr(self, 'status_bar', None)
        if status_bar is not None and self._agent_shutdown_error:
            status_bar.showMessage(
                '停止 Agent 时遇到问题，正在重试…'
                if getattr(self, 'language', 'zh') == 'zh' else
                'Agent stop encountered an issue; retrying…'
            )
        self._schedule_agent_shutdown_poll()

    def _ensure_code_merge_panel(self):
        panel = getattr(self, _CODE_MERGE_ATTR, None)
        if panel is not None:
            return panel
        from panels.code_merge_panel import CodeMergePanel
        panel = CodeMergePanel(self.language)
        self._mount_panel(STACK_CODE_MERGE, panel)
        setattr(self, _CODE_MERGE_ATTR, panel)
        self._apply_panel_chrome(panel)
        return panel
