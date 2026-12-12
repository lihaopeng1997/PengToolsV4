# -*- coding: utf-8 -*-
import os
from copy import deepcopy

from PyQt6.QtCore import QEvent, QRectF, QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractSpinBox, QCheckBox, QComboBox, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QPushButton, QSlider,
    QScrollArea, QSizePolicy, QStackedWidget, QStyle, QStyleOptionComboBox,
    QVBoxLayout, QWidget,
)
from ui.file_dialog import get_existing_directory, get_open_file_name, get_save_file_name

from config import DEFAULT_SETTINGS, normalize_settings, save_settings
from ui.field_metrics import (
    CompactStepper, apply_form, size_combo, size_compact_button, size_enum_combo,
    size_field_height, size_line, size_pick_combo, wrap_path_field,
)
from ui.password_field import PasswordField
from ui.aurora_progress import AuroraProgress
from ui.theme_manager import (
    THEME_IDS, THEME_META, preview_swatches, resolve_theme_id, theme_mode,
)

THEME_MODES = ()

THEME_MODE_META = {
    'light': {
        'canonical': 'calm',
        'title_zh': '晴空棱镜',
        'title_en': 'Sky Prism',
        'sub_zh': '晴空浅紫棱镜工作台',
        'sub_en': 'Sky prism modern workbench',
    },
}


class _AiProbeWorker(QThread):
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg

    def run(self):
        try:
            from tools.intranet_llm import list_models, probe_tool_capability
            models = list_models(self.cfg)
            tool_probe = None
            try:
                probe_cfg = dict(self.cfg)
                if not probe_cfg.get('model') and models:
                    probe_cfg['model'] = models[0]
                tool_probe = probe_tool_capability(probe_cfg)
            except Exception:
                tool_probe = None
            self.completed.emit({'models': models, 'tool_probe': tool_probe})
        except Exception as exc:
            self.failed.emit(str(exc))


class ThemePreviewWidget(QWidget):
    """在自身 paintEvent 中绘制微型界面预览，避免父卡片绘制被子控件覆盖。"""

    def __init__(self, theme_id: str, parent=None):
        super().__init__(parent)
        self.theme_id = theme_id
        self._swatches = preview_swatches(theme_id)
        self.setObjectName('theme-card-preview')
        self.setMinimumHeight(56)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def set_theme_id(self, theme_id: str):
        self.theme_id = theme_id
        self._swatches = preview_swatches(theme_id)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = self._swatches
        rect = self.rect()
        # 主背景
        painter.fillRect(rect, QColor(s['bg']))
        # 左侧导航
        sidebar_w = max(14, int(rect.width() * 0.18))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(s['sidebar']))
        painter.drawRoundedRect(2, 2, sidebar_w, rect.height() - 4, 3, 3)
        # 导航项条
        painter.setBrush(QColor(s['primary']))
        painter.setOpacity(0.85)
        painter.drawRoundedRect(5, 10, sidebar_w - 6, 6, 2, 2)
        painter.setOpacity(0.35)
        painter.drawRoundedRect(5, 20, sidebar_w - 8, 5, 2, 2)
        painter.setOpacity(1.0)
        # 内容卡 + 输入区 + 正文六层（夜间也必须可见深色层级）
        card_x = sidebar_w + 8
        card_w = max(24, rect.width() - card_x - 6)
        card_h = max(20, rect.height() - 14)
        painter.setPen(QPen(QColor(s['border']), 1))
        painter.setBrush(QColor(s['surface']))
        painter.drawRoundedRect(card_x, 6, card_w, card_h, 4, 4)
        # 输入区（CODE/INPUT）
        input_bg = QColor(s.get('input') or s['surface'])
        painter.setBrush(input_bg)
        painter.setPen(QPen(QColor(s['border']), 1))
        inp_h = max(8, int(card_h * 0.28))
        painter.drawRoundedRect(card_x + 6, 10, max(16, card_w - 12), inp_h, 3, 3)
        # 分隔线
        painter.setPen(QPen(QColor(s['border']), 1))
        line_y = 12 + inp_h + 2
        painter.drawLine(card_x + 6, line_y, card_x + card_w - 6, line_y)
        # 正文条
        painter.setPen(Qt.PenStyle.NoPen)
        strong = QColor(s.get('text_strong') or s.get('text_muted') or s['border'])
        muted = QColor(s.get('text_muted') or s['border'])
        painter.setBrush(strong)
        painter.setOpacity(0.75)
        painter.drawRoundedRect(card_x + 6, line_y + 5, max(12, card_w // 2), 3, 2, 2)
        painter.setBrush(muted)
        painter.setOpacity(0.45)
        painter.drawRoundedRect(card_x + 6, line_y + 11, max(10, card_w // 3), 3, 2, 2)
        painter.setOpacity(1.0)
        # 主按钮
        btn_w = max(16, min(36, card_w // 3))
        btn_h = 8
        painter.setBrush(QColor(s['primary']))
        painter.drawRoundedRect(card_x + card_w - btn_w - 6, card_h - 2, btn_w, btn_h, 3, 3)
        painter.end()


class ThemeCard(QFrame):
    """自适应外观预览卡：完整微型界面 + 浅色/深色标识。"""

    clicked = pyqtSignal(str)

    def __init__(self, mode_or_theme: str = 'calm', parent=None):
        super().__init__(parent)
        self.theme_id = resolve_theme_id(mode_or_theme)
        self.mode = 'light'
        self.setObjectName('theme-card')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumSize(148, 96)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setProperty('selected', False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        self.preview = ThemePreviewWidget(self.theme_id)
        layout.addWidget(self.preview, 1)
        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(4)
        self.name_label = QLabel()
        self.name_label.setObjectName('theme-card-name')
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        name_row.addWidget(self.name_label, 1)
        self.current_badge = QLabel()
        self.current_badge.setObjectName('theme-current-badge')
        self.current_badge.hide()
        name_row.addWidget(self.current_badge, 0, Qt.AlignmentFlag.AlignRight)
        layout.addLayout(name_row)
        self.subtitle_label = QLabel()
        self.subtitle_label.setObjectName('field-hint')
        self.subtitle_label.setWordWrap(True)
        layout.addWidget(self.subtitle_label)
        self._swatches = preview_swatches(self.theme_id)

    def set_selected(self, selected: bool):
        self.setProperty('selected', selected)
        self.current_badge.setVisible(bool(selected))
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def set_title(self, title: str, *, current_label: str = '', subtitle: str = ''):
        # 标题不带 ✓ 前缀；当前状态用角标
        clean = title[2:].strip() if title.startswith('✓ ') else title
        self.name_label.setText(clean)
        if subtitle:
            self.subtitle_label.setText(subtitle)
            self.subtitle_label.show()
        if current_label:
            self.current_badge.setText(current_label)
        elif not self.current_badge.text():
            self.current_badge.setText('当前使用')

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.mode)
        super().mouseReleaseEvent(event)


class SettingsPanel(QWidget):
    settings_changed = pyqtSignal(object)
    reset_floating_position = pyqtSignal()
    layout_prefs_reset = pyqtSignal()
    floating_opacity_preview = pyqtSignal(int)
    theme_preview = pyqtSignal(str)
    edit_floating_shortcuts = pyqtSignal()
    # 日报提醒已写入 data/daily_report_settings.json，供日报页即时同步
    reminder_settings_changed = pyqtSignal(object)
    # 连接导入完成后通知其他已加载页面即时刷新（载荷为变更分类集合）
    connections_imported = pyqtSignal(object)
    # 模型配置增删改/设默认/导入后通知已加载 AI 页面即时同步
    models_changed = pyqtSignal()

    def __init__(self, settings, language='zh'):
        super().__init__()
        self.language = language
        self._secret_clicks = 0
        self._secret_unlocked = False
        self._ui_theme = 'calm'
        self._settings_save_in_progress = False
        self._settings_save_result = None
        self._ai_save_in_progress = False
        self._reminder_save_in_progress = False
        self._save_feedback_source = None
        self._save_button_states = None
        self._save_badge_gen = 0
        self._settings_label_hosts = []
        self._pending_settings_save_values = None
        self._pending_reminder_save = None
        self._pending_ai_save = None
        self._setup_ui()
        self.load_values(settings)
        self.set_language(language)

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)
        from ui.guided_tour import make_guide_button
        from ui.page_chrome import make_page_header
        self.guide_btn = make_guide_button(self._start_guided_tour, self.language, self)
        header, self.title, self.subtitle = make_page_header(
            '设置',
            '外观、模型服务与本机偏好',
            'settings',
            trailing=self.guide_btn,
        )
        root.addWidget(header)
        self.title.installEventFilter(self)

        self.section_picker = QComboBox()
        self.section_picker.setObjectName('settings-section-picker')
        self.section_picker.setAccessibleName('设置分类')
        self.section_picker.hide()
        root.addWidget(self.section_picker)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(16)
        self.section_nav = QListWidget()
        self.section_nav.setObjectName('settings-section-nav')
        self.section_nav.setFixedWidth(196)
        self.section_nav.setAccessibleName('设置分类')
        body.addWidget(self.section_nav)
        self.sections_stack = QStackedWidget()
        self.sections_stack.setObjectName('settings-section-stack')
        self.sections_stack.setMinimumWidth(0)
        body.addWidget(self.sections_stack, 1)
        self._settings_body_layout = body
        root.addLayout(body, 1)
        self.section_nav.currentRowChanged.connect(self._select_section)
        self.section_picker.currentIndexChanged.connect(self._select_section)

        self.appearance_group = QGroupBox()
        self.appearance_group.setObjectName('settings-appearance-card')
        self.appearance_group.setProperty('settingsSectionCard', True)
        appearance_outer = QVBoxLayout(self.appearance_group)
        appearance_outer.setSpacing(12)
        brand = QFrame()
        brand.setObjectName('settings-brand-showcase')
        brand_row = QHBoxLayout(brand)
        brand_row.setContentsMargins(18, 18, 18, 18)
        brand_row.setSpacing(16)
        from ui.icons import brand_pixmap
        from ui.theme_manager import ThemeManager
        brand_icon = QLabel()
        brand_icon.setPixmap(brand_pixmap('app_mark', 40, ThemeManager.instance().token('PRIMARY')))
        brand_icon.setFixedSize(48, 48)
        brand_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_row.addWidget(brand_icon)
        brand_text = QVBoxLayout()
        self.brand_title = QLabel('晴空棱镜 / Prism')
        self.brand_title.setObjectName('settings-brand-title')
        self.brand_description = QLabel('淡紫磨砂 · 冰白工作区 · 清晰的信息层级')
        self.brand_description.setObjectName('field-hint')
        self.brand_description.setWordWrap(True)
        brand_text.addWidget(self.brand_title)
        brand_text.addWidget(self.brand_description)
        brand_row.addLayout(brand_text, 1)
        appearance_outer.addWidget(brand)

        # 说明收进分组 tooltip，避免标题下再叠一行提示
        self.theme_hint = QLabel()
        self.theme_hint.setObjectName('field-hint')
        self.theme_hint.setWordWrap(True)
        self.theme_hint.hide()
        self.theme_title = self.theme_hint  # 兼容旧引用
        self.theme_note = QLabel()
        self.theme_note.hide()

        # 单一晴空棱镜架构：删除 Light/Dark 选择入口
        self.theme_grid = QGridLayout()
        self.theme_grid.setSpacing(10)
        self._theme_cards = {}

        appearance = QFormLayout()
        apply_form(appearance)
        self.theme_label = QLabel('外观主题')
        self.theme_display = QLabel('晴空棱镜 (Sky Prism)')
        self.theme_display.setObjectName('settings-theme-display')
        appearance.addRow(self.theme_label, self.theme_display)
        self.font_size = CompactStepper(10, 18, 13, suffix='')
        self.font_unit_label = QLabel('px')
        self.font_unit_label.setObjectName('font-size-unit-label')
        font_row = QWidget()
        font_row_layout = QHBoxLayout(font_row)
        font_row_layout.setContentsMargins(0, 0, 0, 0)
        font_row_layout.setSpacing(8)
        font_row_layout.addWidget(self.font_size)
        font_row_layout.addWidget(self.font_unit_label, 0, Qt.AlignmentFlag.AlignVCenter)
        font_row_layout.addStretch(1)
        self.font_size_row = font_row
        self.font_label = QLabel()
        appearance.addRow(self.font_label, font_row)
        self.density_combo = QComboBox()
        self.density_combo.setObjectName('density-combo')
        self.density_combo.addItem('紧凑', 'compact')
        self.density_combo.addItem('舒适', 'comfortable')
        size_enum_combo(self.density_combo)
        self.density_label = QLabel()
        appearance.addRow(self.density_label, self.density_combo)
        self.sidebar_collapsed_check = QCheckBox()
        self.sidebar_collapsed_check.setObjectName('sidebar-collapsed-check')
        self.sidebar_collapsed_label = QLabel()
        appearance.addRow(self.sidebar_collapsed_label, self.sidebar_collapsed_check)
        self.language_combo = QComboBox()
        self.language_combo.addItem('中文', 'zh')
        self.language_combo.addItem('English', 'en')
        size_enum_combo(self.language_combo)
        self.default_language_label = QLabel()
        appearance.addRow(self.default_language_label, self.language_combo)
        self.home_username_edit = QLineEdit()
        self.home_username_edit.setObjectName('settings-home-username')
        self.home_username_edit.setMaxLength(20)
        self.home_username_edit.setClearButtonEnabled(True)
        self.home_username_label = QLabel()
        appearance.addRow(self.home_username_label, self.home_username_edit)
        self.reset_layout_btn = QPushButton()
        size_compact_button(self.reset_layout_btn)
        self.reset_layout_btn.clicked.connect(self._reset_layout_prefs)
        self.reset_layout_label = QLabel()
        appearance.addRow(self.reset_layout_label, self.reset_layout_btn)
        self.requirement_status_btn = QPushButton('配置任务状态…')
        size_compact_button(self.requirement_status_btn)
        from ui.requirement_workflow_editor import open_status_editor
        self.requirement_status_btn.clicked.connect(lambda: open_status_editor(self))
        self.requirement_workflow_btn = QPushButton('配置任务进度节点…')
        size_compact_button(self.requirement_workflow_btn)
        from ui.requirement_workflow_editor import open_workflow_editor
        self.requirement_workflow_btn.clicked.connect(lambda: open_workflow_editor(self))
        workflow_buttons = QWidget()
        workflow_buttons_layout = QHBoxLayout(workflow_buttons)
        workflow_buttons_layout.setContentsMargins(0, 0, 0, 0)
        workflow_buttons_layout.addWidget(self.requirement_status_btn)
        workflow_buttons_layout.addWidget(self.requirement_workflow_btn)
        workflow_buttons_layout.addStretch()
        appearance.addRow('需求管理', workflow_buttons)
        appearance_outer.addLayout(appearance)

        self.float_group = QGroupBox()
        self.float_group.setObjectName('settings-floating-card')
        self.float_group.setProperty('settingsSectionCard', True)
        floating = QFormLayout(self.float_group)
        apply_form(floating)
        opacity_row = QWidget()
        opacity_layout = QHBoxLayout(opacity_row)
        opacity_layout.setContentsMargins(0, 0, 0, 0)
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(45, 100)
        self.opacity.valueChanged.connect(self._preview_opacity)
        opacity_layout.addWidget(self.opacity, 1)
        self.opacity_value = QLabel()
        self.opacity_value.setObjectName('settings-value')
        opacity_layout.addWidget(self.opacity_value)
        self.opacity_label = QLabel()
        floating.addRow(self.opacity_label, opacity_row)
        self.always_on_top = QCheckBox()
        self.always_on_top_label = QLabel()
        floating.addRow(self.always_on_top_label, self.always_on_top)
        self.show_on_startup = QCheckBox()
        self.show_on_startup_label = QLabel()
        floating.addRow(self.show_on_startup_label, self.show_on_startup)
        self.reset_position_btn = QPushButton()
        size_compact_button(self.reset_position_btn)
        self.reset_position_btn.clicked.connect(self.reset_floating_position.emit)
        self.reset_position_label = QLabel()
        floating.addRow(self.reset_position_label, self.reset_position_btn)

        # 快捷入口独立分组，避免与透明度/置顶混在一起
        self.shortcuts_group = QGroupBox()
        self.shortcuts_group.setObjectName('settings-shortcuts-card')
        self.shortcuts_group.setProperty('settingsSectionCard', True)
        shortcuts_form = QFormLayout(self.shortcuts_group)
        apply_form(shortcuts_form)
        self.edit_shortcuts_btn = QPushButton()
        self.edit_shortcuts_btn.clicked.connect(self.edit_floating_shortcuts.emit)
        self.edit_shortcuts_label = QLabel()
        shortcuts_form.addRow(self.edit_shortcuts_label, self.edit_shortcuts_btn)
        self.shortcuts_summary = QLabel()
        self.shortcuts_summary.setObjectName('field-hint')
        self.shortcuts_summary.setWordWrap(True)
        shortcuts_form.addRow(self.shortcuts_summary)

        # 日报提醒（从日报页迁入）
        self.reminder_group = QGroupBox()
        self.reminder_group.setObjectName('settings-reminder-card')
        self.reminder_group.setProperty('settingsSectionCard', True)
        reminder_form = QFormLayout(self.reminder_group)
        apply_form(reminder_form)
        self.reminder_enabled = QCheckBox()
        self.reminder_enabled_label = QLabel()
        reminder_form.addRow(self.reminder_enabled_label, self.reminder_enabled)
        self.reminder_time = CompactStepper(0, 23, 17)
        try:
            from PyQt6.QtWidgets import QTimeEdit
            from PyQt6.QtCore import QTime
            self.reminder_time = QTimeEdit()
            self.reminder_time.setObjectName('settings-reminder-time')
            self.reminder_time.setDisplayFormat('HH:mm')
            size_field_height(self.reminder_time)
            self.reminder_time.setFixedWidth(124)
            self.reminder_time.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._reminder_uses_timeedit = True
        except Exception:
            self.reminder_time = CompactStepper(0, 23, 17)
            self._reminder_uses_timeedit = False
        self.reminder_time_label = QLabel()
        reminder_form.addRow(self.reminder_time_label, self.reminder_time)

        noon_row = QWidget()
        noon_l = QHBoxLayout(noon_row)
        noon_l.setContentsMargins(0, 0, 0, 0)
        noon_l.setSpacing(10)
        self.reminder_noon_enabled = QCheckBox()
        noon_l.addWidget(self.reminder_noon_enabled)
        if getattr(self, '_reminder_uses_timeedit', False):
            from PyQt6.QtWidgets import QTimeEdit
            self.reminder_noon_time = QTimeEdit()
            self.reminder_noon_time.setObjectName('settings-reminder-time')
            self.reminder_noon_time.setDisplayFormat('HH:mm')
            size_field_height(self.reminder_noon_time)
            self.reminder_noon_time.setFixedWidth(124)
            self.reminder_noon_time.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        else:
            self.reminder_noon_time = CompactStepper(0, 23, 12)
        noon_l.addWidget(self.reminder_noon_time)
        noon_l.addStretch(1)
        self.reminder_noon_label = QLabel()
        reminder_form.addRow(self.reminder_noon_label, noon_row)

        self.quick_jot_hotkey = QComboBox()
        self.quick_jot_hotkey.setEditable(True)
        self.quick_jot_hotkey.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        size_enum_combo(self.quick_jot_hotkey, min_w=200, max_w=280)
        for hk_label, hk_val in (
            ('Alt+Shift+D（推荐）', 'Alt+Shift+D'),
            ('Ctrl+Alt+D', 'Ctrl+Alt+D'),
            ('Alt+Q', 'Alt+Q'),
            ('Ctrl+Shift+J', 'Ctrl+Shift+J'),
            ('关闭热键', ''),
        ):
            self.quick_jot_hotkey.addItem(hk_label, hk_val)
        self.quick_jot_hotkey_label = QLabel()
        reminder_form.addRow(self.quick_jot_hotkey_label, self.quick_jot_hotkey)

        self.quick_jot_timestamp = QCheckBox()
        self.quick_jot_timestamp_label = QLabel()
        reminder_form.addRow(self.quick_jot_timestamp_label, self.quick_jot_timestamp)

        # 早晨项目进度 AI 提醒配置
        briefing_row1 = QWidget()
        br1_l = QHBoxLayout(briefing_row1)
        br1_l.setContentsMargins(0, 0, 0, 0)
        br1_l.setSpacing(10)
        self.briefing_enabled = QCheckBox()
        br1_l.addWidget(self.briefing_enabled)
        if getattr(self, '_reminder_uses_timeedit', False):
            from PyQt6.QtWidgets import QTimeEdit
            self.briefing_time = QTimeEdit()
            self.briefing_time.setObjectName('settings-reminder-time')
            self.briefing_time.setDisplayFormat('HH:mm')
            size_field_height(self.briefing_time)
            self.briefing_time.setFixedWidth(124)
            self.briefing_time.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        else:
            self.briefing_time = CompactStepper(0, 23, 9)
        br1_l.addWidget(self.briefing_time)
        self.briefing_weekdays = QCheckBox()
        br1_l.addWidget(self.briefing_weekdays)
        br1_l.addStretch(1)
        self.briefing_label = QLabel()
        reminder_form.addRow(self.briefing_label, briefing_row1)

        briefing_row2 = QWidget()
        br2_l = QHBoxLayout(briefing_row2)
        br2_l.setContentsMargins(0, 0, 0, 0)
        br2_l.setSpacing(10)
        self.briefing_ai_enabled = QCheckBox()
        br2_l.addWidget(self.briefing_ai_enabled)
        self.briefing_model = QComboBox()
        size_enum_combo(self.briefing_model, min_w=190, max_w=280)
        br2_l.addWidget(self.briefing_model)
        self.briefing_preview_btn = QPushButton()
        size_compact_button(self.briefing_preview_btn)
        self.briefing_preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.briefing_preview_btn.clicked.connect(self._preview_morning_briefing)
        br2_l.addWidget(self.briefing_preview_btn)
        br2_l.addStretch(1)
        self.briefing_ai_label = QLabel()
        reminder_form.addRow(self.briefing_ai_label, briefing_row2)

        self.reminder_save_btn = QPushButton()
        size_compact_button(self.reminder_save_btn)
        self.reminder_save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reminder_save_btn.clicked.connect(self._save_reminder_settings)
        reminder_save_row = QWidget()
        reminder_save_l = QHBoxLayout(reminder_save_row)
        reminder_save_l.setContentsMargins(0, 4, 0, 0)
        reminder_save_l.setSpacing(10)
        reminder_save_l.addWidget(self.reminder_save_btn)
        self.reminder_save_hint = QLabel('也可直接点右下角「应用并保存偏好」统一保存')
        self.reminder_save_hint.setObjectName('field-hint')
        reminder_save_l.addWidget(self.reminder_save_hint, 1)
        reminder_form.addRow('', reminder_save_row)

        self.behavior_group = QGroupBox()
        self.behavior_group.setObjectName('settings-behavior-card')
        self.behavior_group.setProperty('settingsSectionCard', True)
        behavior = QFormLayout(self.behavior_group)
        apply_form(behavior)
        self.close_ask = QCheckBox()
        self.close_ask_label = QLabel()
        behavior.addRow(self.close_ask_label, self.close_ask)
        self.close_default_action = QComboBox()
        size_combo(self.close_default_action, 'md')
        self.close_default_action.addItem('', 'minimize')
        self.close_default_action.addItem('', 'exit')
        self.close_default_label = QLabel()
        behavior.addRow(self.close_default_label, self.close_default_action)
        self.close_behavior_hint = QLabel()
        self.close_behavior_hint.setObjectName('field-hint')
        self.close_behavior_hint.setWordWrap(True)
        behavior.addRow(self.close_behavior_hint)
        self.copy_duration = QComboBox()
        size_combo(self.copy_duration, 'sm')
        for milliseconds in (1000, 1500, 2000, 3000):
            self.copy_duration.addItem(f'{milliseconds / 1000:g} s', milliseconds)
        self.copy_duration_label = QLabel()
        behavior.addRow(self.copy_duration_label, self.copy_duration)
        self.safety_note = QLabel()
        self.safety_note.setObjectName('ops-safety-note')
        self.safety_note.setWordWrap(True)
        self.safety_note.hide()  # 仅「直接退出」时显示
        behavior.addRow(self.safety_note)
        self.close_ask.toggled.connect(self._refresh_close_behavior_hint)
        self.close_default_action.currentIndexChanged.connect(self._refresh_close_behavior_hint)

        self.keep_awake_group = QGroupBox()
        self.keep_awake_group.setObjectName('settings-keep-awake-card')
        self.keep_awake_group.setProperty('settingsSectionCard', True)
        keep_awake = QFormLayout(self.keep_awake_group)
        apply_form(keep_awake)
        self.keep_awake_enabled = QCheckBox()
        self.keep_awake_enabled_label = QLabel()
        keep_awake.addRow(self.keep_awake_enabled_label, self.keep_awake_enabled)
        self.keep_awake_interval = CompactStepper(1, 60, 5)
        self.keep_awake_interval_label = QLabel()
        keep_awake.addRow(self.keep_awake_interval_label, self.keep_awake_interval)
        self.keep_awake_note = QLabel()
        self.keep_awake_note.setWordWrap(True)
        self.keep_awake_note.setMinimumHeight(42)
        self.keep_awake_note.setObjectName('ops-safety-note')
        keep_awake.addRow(self.keep_awake_note)
        self.keep_awake_group.hide()

        # 安测 / 安全基线
        self.security_group = QGroupBox()
        self.security_group.setObjectName('settings-security-card')
        self.security_group.setProperty('settingsSectionCard', True)
        security = QFormLayout(self.security_group)
        apply_form(security)
        self.security_ssl_verify = QCheckBox()
        self.security_ssl_verify_label = QLabel()
        security.addRow(self.security_ssl_verify_label, self.security_ssl_verify)
        self.security_confirm_remote = QCheckBox()
        self.security_confirm_remote_label = QLabel()
        security.addRow(self.security_confirm_remote_label, self.security_confirm_remote)
        self.intranet_open_label = QLabel()
        self.intranet_open = QCheckBox()
        self.intranet_open_label.setToolTip(
            '内网模式：默认显示日志原文，放宽分析完整性，并跳过先看计划。'
            '模型确认只在所选地址被证明是内网时免除。'
            '读写白名单、私网校验、主键校验、事务未知处理不受影响。修改后需重启生效。')
        self.intranet_open.setToolTip(self.intranet_open_label.toolTip())
        security.addRow(self.intranet_open_label, self.intranet_open)
        self.diag_export_btn = QPushButton()
        size_compact_button(self.diag_export_btn)
        self.diag_export_btn.clicked.connect(self._export_diagnostics)
        security.addRow(self.diag_export_btn)
        self.diag_export_status = QLabel()
        self.diag_export_status.setObjectName('field-hint')
        self.diag_export_status.setWordWrap(True)
        security.addRow(self.diag_export_status)
        self.conn_transfer_label = QLabel()
        conn_transfer_box = QWidget(self.security_group)
        conn_transfer_row = QHBoxLayout(conn_transfer_box)
        conn_transfer_row.setContentsMargins(0, 0, 0, 0)
        conn_transfer_row.setSpacing(8)
        self.conn_export_btn = QPushButton(conn_transfer_box)
        size_compact_button(self.conn_export_btn)
        self.conn_export_btn.clicked.connect(lambda: self._export_connections_bundle())
        self.conn_import_btn = QPushButton(conn_transfer_box)
        size_compact_button(self.conn_import_btn)
        self.conn_import_btn.clicked.connect(lambda: self._import_connections_bundle())
        conn_transfer_row.addWidget(self.conn_export_btn)
        conn_transfer_row.addWidget(self.conn_import_btn)
        conn_transfer_row.addStretch(1)
        security.addRow(self.conn_transfer_label, conn_transfer_box)
        self.conn_transfer_status = QLabel()
        self.conn_transfer_status.setObjectName('field-hint')
        self.conn_transfer_status.setWordWrap(True)
        security.addRow(self.conn_transfer_status)
        self.security_note = QLabel()
        self.security_note.setObjectName('ops-safety-note')
        self.security_note.setWordWrap(True)
        security.addRow(self.security_note)

        self.oracle_group = QGroupBox()
        self.oracle_group.setObjectName('settings-oracle-card')
        self.oracle_group.setProperty('settingsSectionCard', True)
        oracle_form = QFormLayout(self.oracle_group)
        apply_form(oracle_form)
        self.oracle_mode = QComboBox()
        self.oracle_mode.addItem('', 'auto')
        self.oracle_mode.addItem('Thin', 'thin')
        self.oracle_mode.addItem('Thick', 'thick')
        size_enum_combo(self.oracle_mode, min_w=200, max_w=280)
        self.oracle_mode_label = QLabel()
        oracle_form.addRow(self.oracle_mode_label, self.oracle_mode)
        self.oracle_home = QLineEdit()
        self.oracle_home_browse = QPushButton()
        size_compact_button(self.oracle_home_browse)
        self.oracle_home_browse.clicked.connect(self._browse_oracle_home)
        self.oracle_home_label = QLabel()
        oracle_form.addRow(self.oracle_home_label, wrap_path_field(self.oracle_home, self.oracle_home_browse))
        self.oracle_oci = QLineEdit()
        self.oracle_oci_browse = QPushButton()
        size_compact_button(self.oracle_oci_browse)
        self.oracle_oci_browse.clicked.connect(self._browse_oracle_oci)
        self.oracle_oci_label = QLabel()
        oracle_form.addRow(self.oracle_oci_label, wrap_path_field(self.oracle_oci, self.oracle_oci_browse))
        self.oracle_diag_btn = QPushButton()
        size_compact_button(self.oracle_diag_btn)
        self.oracle_diag_btn.clicked.connect(self._diagnose_oracle_client)
        oracle_form.addRow(self.oracle_diag_btn)
        self.oracle_status = QLabel()
        self.oracle_status.setObjectName('field-hint')
        self.oracle_status.setWordWrap(True)
        oracle_form.addRow(self.oracle_status)
        self.oracle_note = QLabel()
        self.oracle_note.setObjectName('ops-safety-note')
        self.oracle_note.setWordWrap(True)
        oracle_form.addRow(self.oracle_note)

        self.oceanbase_group = QGroupBox()
        self.oceanbase_group.setObjectName('settings-oceanbase-card')
        self.oceanbase_group.setProperty('settingsSectionCard', True)
        oceanbase_form = QFormLayout(self.oceanbase_group)
        apply_form(oceanbase_form)
        self.oceanbase_driver = QComboBox()
        self.oceanbase_driver.setEditable(True)
        self.oceanbase_driver.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        size_enum_combo(self.oceanbase_driver, min_w=280, max_w=16777215)
        self.oceanbase_driver_label = QLabel()
        self.oceanbase_refresh_btn = QPushButton()
        size_compact_button(self.oceanbase_refresh_btn)
        self.oceanbase_refresh_btn.clicked.connect(self._refresh_oceanbase_drivers)
        driver_row = QWidget()
        driver_layout = QHBoxLayout(driver_row)
        driver_layout.setContentsMargins(0, 0, 0, 0)
        driver_layout.setSpacing(8)
        driver_layout.addWidget(self.oceanbase_driver, 1)
        driver_layout.addWidget(self.oceanbase_refresh_btn)
        oceanbase_form.addRow(self.oceanbase_driver_label, driver_row)
        self.oceanbase_agent_jar = QLineEdit()
        self.oceanbase_agent_jar.setPlaceholderText('dbx-agent-oceanbase-oracle-*.jar')
        self.oceanbase_agent_jar_browse = QPushButton()
        size_compact_button(self.oceanbase_agent_jar_browse)
        self.oceanbase_agent_jar_browse.clicked.connect(self._browse_oceanbase_agent_jar)
        self.oceanbase_agent_jar_label = QLabel()
        oceanbase_form.addRow(
            self.oceanbase_agent_jar_label,
            wrap_path_field(self.oceanbase_agent_jar, self.oceanbase_agent_jar_browse),
        )
        self.oceanbase_java_bin = QLineEdit()
        self.oceanbase_java_bin.setPlaceholderText('java.exe，留空则用 PATH')
        self.oceanbase_java_browse = QPushButton()
        size_compact_button(self.oceanbase_java_browse)
        self.oceanbase_java_browse.clicked.connect(self._browse_oceanbase_java)
        self.oceanbase_java_label = QLabel()
        oceanbase_form.addRow(
            self.oceanbase_java_label,
            wrap_path_field(self.oceanbase_java_bin, self.oceanbase_java_browse),
        )
        self.oceanbase_status = QLabel()
        self.oceanbase_status.setObjectName('field-hint')
        self.oceanbase_status.setWordWrap(True)
        oceanbase_form.addRow(self.oceanbase_status)
        self.oceanbase_note = QLabel()
        self.oceanbase_note.setObjectName('ops-safety-note')
        self.oceanbase_note.setWordWrap(True)
        oceanbase_form.addRow(self.oceanbase_note)

        self.ai_group = QGroupBox()
        self.ai_group.setObjectName('settings-ai-card')
        self.ai_group.setProperty('settingsSectionCard', True)
        ai_outer = QVBoxLayout(self.ai_group)
        self.ai_list = QListWidget()
        self.ai_list.setObjectName('settings-model-list')
        self.ai_list.setFixedHeight(72)
        self.ai_list.currentItemChanged.connect(self._on_ai_item_changed)
        ai_outer.addWidget(self.ai_list)
        ai_crud = QHBoxLayout()
        self.ai_new_btn = QPushButton()
        size_compact_button(self.ai_new_btn)
        self.ai_new_btn.clicked.connect(self._new_model_config)
        self.ai_copy_btn = QPushButton()
        size_compact_button(self.ai_copy_btn)
        self.ai_copy_btn.clicked.connect(self._copy_model_config)
        self.ai_del_btn = QPushButton()
        size_compact_button(self.ai_del_btn)
        self.ai_del_btn.clicked.connect(self._delete_model_config)
        self.ai_default_btn = QPushButton()
        size_compact_button(self.ai_default_btn)
        self.ai_default_btn.clicked.connect(self._set_default_model_config)
        self.ai_import_btn = QPushButton()
        size_compact_button(self.ai_import_btn)
        self.ai_import_btn.clicked.connect(self._import_claude_code_config)
        self.ai_transfer_btn = QPushButton()
        size_compact_button(self.ai_transfer_btn)
        self.ai_transfer_menu = QMenu(self.ai_transfer_btn)
        self.ai_export_conn_action = self.ai_transfer_menu.addAction('')
        self.ai_export_conn_action.triggered.connect(lambda: self._export_connections_bundle(('models',)))
        self.ai_import_conn_action = self.ai_transfer_menu.addAction('')
        self.ai_import_conn_action.triggered.connect(lambda: self._import_connections_bundle(('models',)))
        self.ai_transfer_btn.setMenu(self.ai_transfer_menu)
        for btn in (self.ai_new_btn, self.ai_copy_btn, self.ai_del_btn, self.ai_default_btn, self.ai_import_btn, self.ai_transfer_btn):
            ai_crud.addWidget(btn)
        ai_crud.addStretch(1)
        ai_outer.addLayout(ai_crud)
        ai_form = QFormLayout()
        apply_form(ai_form)
        ai_advanced_form = QFormLayout()
        apply_form(ai_advanced_form)
        self.ai_name = QLineEdit()
        size_line(self.ai_name, 'path')
        self.ai_name_label = QLabel()
        self.ai_provider = QComboBox()
        self.ai_provider.addItem('内网兼容服务', 'intranet')
        self.ai_provider.addItem('DeepSeek', 'deepseek')
        size_enum_combo(self.ai_provider, min_w=160, max_w=16777215)
        self.ai_provider_label = QLabel()
        # 接口协议与服务商同一行，不增加表单行数（保存按钮保持在首屏）
        self.ai_protocol = QComboBox()
        self.ai_protocol.addItem('OpenAI 兼容', 'openai')
        self.ai_protocol.addItem('Anthropic · Claude Code', 'anthropic')
        size_enum_combo(self.ai_protocol, min_w=240, max_w=16777215)
        self.ai_provider_row = QWidget()
        provider_row_layout = QHBoxLayout(self.ai_provider_row)
        provider_row_layout.setContentsMargins(0, 0, 0, 0)
        provider_row_layout.setSpacing(8)
        provider_row_layout.addWidget(self.ai_provider, 1)
        provider_row_layout.addWidget(self.ai_protocol, 1)
        self.ai_enabled = QCheckBox()
        self.ai_enabled_label = QLabel()
        self.ai_agent_capability = QComboBox()
        self.ai_agent_capability.addItem('未声明（安全默认）', 'unknown')
        self.ai_agent_capability.addItem('原生工具调用', 'native_tools')
        self.ai_agent_capability.addItem('严格 JSON 协议', 'strict_json')
        self.ai_agent_capability.addItem('仅文本 / 草稿', 'text_only')
        size_enum_combo(self.ai_agent_capability, min_w=200, max_w=300)
        self.ai_agent_capability_label = QLabel()
        self.ai_context_window = QComboBox()
        for label, val in (
            ('自动识别（默认 128K）', 0),
            ('32K tokens', 32_000),
            ('64K tokens', 64_000),
            ('128K tokens', 128_000),
            ('200K tokens', 200_000),
            ('256K tokens', 256_000),
            ('512K tokens', 512_000),
            ('1M tokens', 1_000_000),
        ):
            self.ai_context_window.addItem(label, val)
        size_enum_combo(self.ai_context_window, min_w=200, max_w=300)
        self.ai_context_window_label = QLabel()
        self.ai_agent_reasoning_fields = QLineEdit()
        self.ai_agent_reasoning_fields.setPlaceholderText('reasoning_content, reasoning_summary')
        size_line(self.ai_agent_reasoning_fields, 'std')
        self.ai_agent_reasoning_fields_label = QLabel()
        self.ai_agent_deadline_seconds = CompactStepper(1, 600, 60, suffix=' s')
        self.ai_agent_deadline_seconds_label = QLabel()
        self.ai_agent_deadline_seconds.invalidInput.connect(
            lambda raw: self._on_ai_stepper_invalid(self.ai_agent_deadline_seconds, self.ai_agent_deadline_seconds_label, raw)
        )
        self.ai_agent_max_turn_seconds = CompactStepper(1, 3600, 600, suffix=' s')
        self.ai_agent_max_turn_seconds_label = QLabel()
        self.ai_agent_max_turn_seconds.invalidInput.connect(
            lambda raw: self._on_ai_stepper_invalid(self.ai_agent_max_turn_seconds, self.ai_agent_max_turn_seconds_label, raw)
        )
        self.ai_agent_max_reasoning_bytes = QComboBox()
        self.ai_agent_max_text_bytes = QComboBox()
        self.ai_agent_max_tool_argument_bytes = QComboBox()
        self.ai_agent_max_raw_buffer_bytes = QComboBox()
        agent_buffer_options = (
            (self.ai_agent_max_reasoning_bytes, (64, 128, 256, 512, 1024)),
            (self.ai_agent_max_text_bytes, (128, 256, 512, 1024, 2048)),
            (self.ai_agent_max_tool_argument_bytes, (32, 64, 128, 256, 512)),
            (self.ai_agent_max_raw_buffer_bytes, (512, 1024, 2048, 4096, 8192)),
        )
        for combo, sizes in agent_buffer_options:
            for kib in sizes:
                combo.addItem(f'{kib} KiB', kib * 1024)
            size_enum_combo(combo, min_w=120, max_w=180)
        self.ai_agent_max_reasoning_bytes_label = QLabel()
        self.ai_agent_max_text_bytes_label = QLabel()
        self.ai_agent_max_tool_argument_bytes_label = QLabel()
        self.ai_agent_max_raw_buffer_bytes_label = QLabel()
        self.ai_project = QComboBox()
        size_pick_combo(self.ai_project)
        self.ai_project_label = QLabel()
        self.ai_base_url = QLineEdit()
        self.ai_base_url.setPlaceholderText('http://192.0.2.10:18002/v1')
        self.ai_base_url_label = QLabel()
        self.ai_base_url_row = wrap_path_field(self.ai_base_url)
        self.ai_model = QLineEdit()
        self.ai_model.setPlaceholderText('qwen3.8')
        size_line(self.ai_model, 'std')
        self._ai_available_models = []
        self.ai_model_label = QLabel()
        self.ai_token_row = PasswordField(self.language)
        self.ai_token_label = QLabel()
        self.ai_app_tag = QLineEdit()
        self.ai_app_tag.setPlaceholderText('一般不用填')
        size_line(self.ai_app_tag, 'std')
        self.ai_app_tag_label = QLabel()
        self.ai_timeout = CompactStepper(5, 300, 120, suffix=' s')
        self.ai_timeout_label = QLabel()
        self.ai_timeout.invalidInput.connect(
            lambda raw: self._on_ai_stepper_invalid(self.ai_timeout, self.ai_timeout_label, raw)
        )
        self.ai_ssl_verify = QCheckBox()
        self.ai_ssl_label = QLabel()
        self.ai_supports_vision = QCheckBox()
        self.ai_supports_vision_label = QLabel()
        self.ai_action_row = QWidget()
        self.ai_action_row.setObjectName('settings-model-actions')
        probe_layout = QHBoxLayout(self.ai_action_row)
        probe_layout.setContentsMargins(0, 0, 0, 0)
        probe_layout.setSpacing(8)
        self.ai_probe_btn = QPushButton()
        size_compact_button(self.ai_probe_btn)
        self.ai_probe_btn.clicked.connect(self._probe_intranet_model)
        probe_layout.addWidget(self.ai_probe_btn)
        self.ai_save_btn = QPushButton()
        size_compact_button(self.ai_save_btn)
        self.ai_save_btn.clicked.connect(self._save_intranet_model)
        probe_layout.addWidget(self.ai_save_btn)
        self.ai_skill_btn = QPushButton()
        size_compact_button(self.ai_skill_btn)
        self.ai_skill_btn.clicked.connect(self._install_harness_skill)
        probe_layout.addWidget(self.ai_skill_btn)
        self.ai_scan_btn = QPushButton()
        size_compact_button(self.ai_scan_btn)
        self.ai_scan_btn.clicked.connect(self._scan_project_tables)
        probe_layout.addWidget(self.ai_scan_btn)
        probe_layout.addStretch(1)
        self.ai_status = QLabel()
        self.ai_status.setObjectName('field-hint')
        self.ai_status.setWordWrap(True)
        self.ai_enable_native_tools_btn = QPushButton('一键启用原生工具并保存')
        size_compact_button(self.ai_enable_native_tools_btn)
        self.ai_enable_native_tools_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ai_enable_native_tools_btn.clicked.connect(self._apply_detected_native_tools)
        self.ai_enable_native_tools_btn.hide()
        self._ai_status_row = QWidget()
        status_row_layout = QHBoxLayout(self._ai_status_row)
        status_row_layout.setContentsMargins(0, 0, 0, 0)
        status_row_layout.setSpacing(8)
        status_row_layout.addWidget(self.ai_status, 1)
        status_row_layout.addWidget(self.ai_enable_native_tools_btn, 0)
        self.ai_note = QLabel()
        self.ai_note.setObjectName('ops-safety-note')
        self.ai_note.setWordWrap(True)
        # Keep the connection identity and its dedicated save action in the
        # first viewport. Advanced response/Agent tuning remains available in
        # an explicit, non-persistent disclosure below it.
        ai_form.addRow(self.ai_name_label, self.ai_name)
        ai_form.addRow(self.ai_provider_label, self.ai_provider_row)
        ai_form.addRow(self.ai_enabled_label, self.ai_enabled)
        ai_form.addRow(self.ai_base_url_label, self.ai_base_url_row)
        ai_form.addRow(self.ai_model_label, self.ai_model)
        ai_form.addRow(self.ai_token_label, self.ai_token_row)
        ai_form.addRow(self.ai_action_row)
        ai_form.addRow(self._ai_status_row)
        ai_outer.addLayout(ai_form)

        self.ai_advanced_toggle = QPushButton()
        self.ai_advanced_toggle.setObjectName('settings-advanced-toggle')
        self.ai_advanced_toggle.setCheckable(True)
        self.ai_advanced_toggle.setChecked(False)
        self.ai_advanced_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ai_advanced_toggle.toggled.connect(self._set_ai_advanced_visible)
        ai_outer.addWidget(self.ai_advanced_toggle)
        self.ai_advanced_host = QWidget()
        self.ai_advanced_host.setObjectName('settings-advanced-host')
        advanced_outer = QVBoxLayout(self.ai_advanced_host)
        advanced_outer.setContentsMargins(0, 0, 0, 0)
        advanced_outer.addLayout(ai_advanced_form)
        ai_advanced_form.addRow(self.ai_agent_capability_label, self.ai_agent_capability)
        ai_advanced_form.addRow(self.ai_context_window_label, self.ai_context_window)
        ai_advanced_form.addRow(self.ai_agent_reasoning_fields_label, self.ai_agent_reasoning_fields)
        ai_advanced_form.addRow(self.ai_agent_deadline_seconds_label, self.ai_agent_deadline_seconds)
        ai_advanced_form.addRow(self.ai_agent_max_turn_seconds_label, self.ai_agent_max_turn_seconds)
        ai_advanced_form.addRow(self.ai_agent_max_reasoning_bytes_label, self.ai_agent_max_reasoning_bytes)
        ai_advanced_form.addRow(self.ai_agent_max_text_bytes_label, self.ai_agent_max_text_bytes)
        ai_advanced_form.addRow(self.ai_agent_max_tool_argument_bytes_label, self.ai_agent_max_tool_argument_bytes)
        ai_advanced_form.addRow(self.ai_agent_max_raw_buffer_bytes_label, self.ai_agent_max_raw_buffer_bytes)
        ai_advanced_form.addRow(self.ai_project_label, self.ai_project)
        ai_advanced_form.addRow(self.ai_app_tag_label, self.ai_app_tag)
        ai_advanced_form.addRow(self.ai_timeout_label, self.ai_timeout)
        ai_advanced_form.addRow(self.ai_ssl_label, self.ai_ssl_verify)
        ai_advanced_form.addRow(self.ai_supports_vision_label, self.ai_supports_vision)
        self.ai_advanced_host.hide()
        ai_outer.addWidget(self.ai_advanced_host)
        ai_outer.addWidget(self.ai_note)
        self._settings_forms = (
            appearance, floating, shortcuts_form, reminder_form, behavior,
            keep_awake, security, oracle_form, oceanbase_form, ai_form, ai_advanced_form,
        )
        self._apply_settings_row_minimums(self._settings_forms)
        self._ai_probe_worker = None
        self._ai_editing_id = ''
        self._ai_loading = False
        self._ai_original_provider = 'intranet'
        self._ai_display_provider = 'intranet'
        self._ai_probe_persist_enabled = None
        self.ai_provider.currentIndexChanged.connect(self._on_ai_provider_changed)
        self.ai_protocol.currentIndexChanged.connect(lambda _i: self._refresh_ai_provider_surface())

        self._layout_sections(is_compact=False)

        self.action_bar = QWidget()
        self.action_bar.setObjectName('settings-action-bar')
        buttons = QHBoxLayout(self.action_bar)
        buttons.setContentsMargins(0, 4, 0, 0)
        buttons.setSpacing(10)
        self.save_status_badge = QLabel('')
        self.save_status_badge.setObjectName('field-hint')
        self.save_status_badge.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        buttons.addWidget(self.save_status_badge, 1)
        self.restore_btn = QPushButton()
        self.restore_btn.setObjectName('btn-secondary')
        self.restore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restore_btn.clicked.connect(self._restore_defaults)
        buttons.addWidget(self.restore_btn)
        self.save_btn = QPushButton()
        self.save_btn.setObjectName('primary-btn')
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self._save)
        buttons.addWidget(self.save_btn)
        root.addWidget(self.action_bar)
        self._save_loading = AuroraProgress(
            self,
            delay_show_ms=0,
            min_visible_ms=420,
            success_linger_ms=1100,
        )
        self._save_loading.setObjectName('settings-save-loading')

    @staticmethod
    def _settings_field_expands(field) -> bool:
        """Fill the shared field column for text/path/secret/slider; keep pickers & spin/time edits intrinsic-width."""
        if field is None:
            return False
        if (
            field.objectName() == 'compact-stepper'
            or bool(field.findChildren(QWidget, 'compact-stepper'))
        ):
            return False
        if isinstance(field, (QComboBox, QCheckBox, QPushButton, QAbstractSpinBox)):
            return False
        if isinstance(field, (QLineEdit, QSlider, QLabel)):
            return True
        if field.findChildren(QSlider):
            return True
        for child_edit in field.findChildren(QLineEdit):
            parent = child_edit.parentWidget()
            if not isinstance(parent, (QAbstractSpinBox, QComboBox)):
                return True
        return False

    def _apply_settings_row_minimums(self, forms, minimum_height: int = 40):
        """对齐各分组表单标签列与行高，保持紧凑舒朗而不撑出大段留白。"""
        label_hosts = []
        for form in forms:
            if form is None:
                continue
            form.setHorizontalSpacing(14)
            form.setVerticalSpacing(6)
            for row in range(form.rowCount() - 1, -1, -1):
                field_item = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
                field = field_item.widget() if field_item is not None else None
                if field is None:
                    continue
                label_item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
                label = label_item.widget() if label_item is not None else None
                # takeRow removes layout items while keeping the underlying
                # widgets alive; removeRow would delete them in Qt.
                taken = form.takeRow(row)
                field_item = taken.fieldItem
                label_item = taken.labelItem
                field = field_item.widget() if field_item is not None else field
                label = label_item.widget() if label_item is not None else label
                # 单行说明/提示块不强加固定最小行高，避免空白行撑大卡片
                is_spanning_note = label is None and isinstance(field, QLabel)
                row_min_h = 0 if is_spanning_note else int(minimum_height)
                host = QWidget()
                host.setObjectName('settings-form-row')
                if row_min_h > 0:
                    host.setMinimumHeight(row_min_h)
                host.setStyleSheet('background-color: transparent;')
                host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
                host.setMinimumWidth(0)
                if isinstance(field, QLabel):
                    field.setMinimumWidth(0)
                    field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                row_layout = QHBoxLayout(host)
                row_layout.setContentsMargins(0, 2 if is_spanning_note else 0, 0, 2 if is_spanning_note else 0)
                expands = SettingsPanel._settings_field_expands(field)
                if expands:
                    row_layout.addWidget(field, 1, Qt.AlignmentFlag.AlignVCenter)
                else:
                    row_layout.addWidget(
                        field,
                        0,
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    )
                    row_layout.addStretch(1)
                if label is None:
                    form.insertRow(row, host)
                else:
                    label_host = QWidget()
                    label_host.setObjectName('settings-form-label')
                    if row_min_h > 0:
                        label_host.setMinimumHeight(row_min_h)
                    label_host.setMinimumWidth(196)
                    label_host.setStyleSheet('background-color: transparent;')
                    label_host.setSizePolicy(
                        QSizePolicy.Policy.Preferred,
                        QSizePolicy.Policy.Minimum,
                    )
                    label_layout = QHBoxLayout(label_host)
                    label_layout.setContentsMargins(0, 0, 12, 0)
                    label_layout.addWidget(
                        label,
                        1,
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    )
                    label_hosts.append(label_host)
                    form.insertRow(row, label_host, host)
        self._settings_label_hosts = label_hosts

    def values(self):
        # XR-06: 以当前已加载/落盘设置作为基底，仅覆盖本表单声明管理的键，
        # 避免未在本表单展示的状态键（如侧栏展开、浮窗位置、上次模型、WebShell 开关等）回落默认。
        base = {}
        try:
            from config import load_settings
            base.update(load_settings() or {})
        except Exception:
            pass
        loaded_base = getattr(self, '_loaded_settings', None)
        if isinstance(loaded_base, dict):
            for k, v in loaded_base.items():
                base.setdefault(k, deepcopy(v))
        base.update({
            'font_size': self.font_size.value(),
            'ui_theme': resolve_theme_id(self._ui_theme),
            'ui_density': self.density_combo.currentData(),
            'sidebar_collapsed': self.sidebar_collapsed_check.isChecked(),
            'floating_opacity': self.opacity.value(),
            'floating_always_on_top': self.always_on_top.isChecked(),
            'floating_show_on_startup': self.show_on_startup.isChecked(),
            'floating_shortcuts': list(getattr(self, '_floating_shortcuts', DEFAULT_SETTINGS.get('floating_shortcuts', [10, 2, 9, 5]))),
            'copy_feedback_ms': self.copy_duration.currentData(),
            'default_language': self.language_combo.currentData(),
            'home_username': ' '.join(self.home_username_edit.text().split()) or 'Lihp',
            'close_ask_each_time': self.close_ask.isChecked(),
            'close_default_action': self.close_default_action.currentData(),
            'keep_awake_enabled': self.keep_awake_enabled.isChecked(),
            'keep_awake_interval_minutes': self.keep_awake_interval.value(),
            # 设置页不提供关闭彩蛋入口，保存时必须保留已解锁状态
            'private_unlocked': bool(getattr(self, '_private_unlocked', False)),
            'security_ssl_verify': self.security_ssl_verify.isChecked(),
            'security_confirm_remote_request': self.security_confirm_remote.isChecked(),
            'intranet_open': self.intranet_open.isChecked(),
            # 生产主机关键词仅配置层维护，UI 不直接编辑
            'security_prod_host_hints': list(
                getattr(self, '_security_prod_host_hints', DEFAULT_SETTINGS.get('security_prod_host_hints') or [])
            ),
            'oracle_client_mode': self.oracle_mode.currentData() or 'auto',
            'oracle_home': self.oracle_home.text().strip(),
            'oracle_oci_lib': self.oracle_oci.text().strip(),
            'oracle_client_lib_dir': self.oracle_home.text().strip(),
            'oceanbase_odbc_driver': self._oceanbase_driver_value(),
            'oceanbase_agent_jar': self.oceanbase_agent_jar.text().strip(),
            'oceanbase_java_bin': self.oceanbase_java_bin.text().strip(),
        })
        return normalize_settings(base)

    def _disable_save_actions(self):
        """Keep the three persistence domains mutually exclusive while writing."""
        if self._save_button_states is None:
            self._save_button_states = {
                button: button.isEnabled()
                for button in (self.save_btn, self.restore_btn,
                               self.ai_save_btn, self.reminder_save_btn)
            }
        for button in self._save_button_states:
            button.setEnabled(False)

    def _restore_save_actions(self):
        states = self._save_button_states
        self._save_button_states = None
        if states is None:
            return
        for button, enabled in states.items():
            button.setEnabled(bool(enabled))

    def _preview_opacity(self, value):
        self.opacity_value.setText(f'{value}%')
        self.floating_opacity_preview.emit(value)

    def _on_theme_clicked(self, mode_or_theme: str):
        """单一晴空棱镜架构：无切换动作。"""
        pass

    def _refresh_theme_cards(self):
        """单一晴空棱镜架构：无多卡刷新动作。"""
        pass

    def _layout_sections(self, is_compact: bool):
        # Existing editors remain alive when switching presentation categories.
        wrap_policy = (
            QFormLayout.RowWrapPolicy.WrapLongRows
            if is_compact else
            QFormLayout.RowWrapPolicy.DontWrapRows
        )
        for form in getattr(self, '_settings_forms', ()):
            form.setRowWrapPolicy(wrap_policy)
        for label_host in getattr(self, '_settings_label_hosts', ()):
            label_host.setMinimumWidth(0 if is_compact else 196)
        if self.sections_stack.count() == 0:
            categories = (
                (self.appearance_group,),
                (self.float_group, self.shortcuts_group),
                (self.reminder_group, self.behavior_group, self.keep_awake_group),
                (self.security_group,),
                (self.oracle_group, self.oceanbase_group),
                (self.ai_group,),
            )
            for groups in categories:
                scroll = QScrollArea()
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QFrame.Shape.NoFrame)
                host = QWidget()
                column = QVBoxLayout(host)
                column.setContentsMargins(0, 0, 8, 8)
                column.setSpacing(16)
                for group in groups:
                    group.setMinimumWidth(0)
                    column.addWidget(group)
                column.addStretch(1)
                scroll.setWidget(host)
                self.sections_stack.addWidget(scroll)
            self.scroll_area = self.sections_stack.widget(0)
        self.section_nav.setVisible(not is_compact)
        self.section_picker.setVisible(is_compact)

    def _fit_ai_provider_controls(self):
        """Fit the provider picker within this responsive form row."""
        if not hasattr(self, 'ai_provider'):
            return

        provider = self.ai_provider
        provider.ensurePolished()
        provider_width = max(160, int(provider.sizeHint().width()) + 16)
        provider_host = provider.parentWidget()
        provider_available = provider_host.contentsRect().width() if provider_host else 0
        if provider_available <= 0:
            provider_available = self.ai_group.contentsRect().width()
        if provider_available > 0:
            provider_width = min(provider_width, provider_available)
        provider.setFixedWidth(max(1, provider_width))

    def _schedule_ai_provider_control_fit(self):
        if hasattr(self, 'ai_provider'):
            QTimer.singleShot(0, self._fit_ai_provider_controls)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_ai_provider_control_fit()
        if hasattr(self, '_save_loading') and self._save_loading.isVisible():
            self._save_loading.place_overlay()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.ApplicationFontChange,
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
        ):
            self._schedule_ai_provider_control_fit()

    def _start_guided_tour(self):
        from ui.guided_tour import start_guided_tour
        zh = self.language == 'zh'
        steps = [
            (
                self.section_nav,
                '按分类快速定位设置项' if zh else 'Browse settings by category',
                '左侧按「外观」「悬浮工具栏」「提醒与关闭」「安全与安测」「数据库客户端」「模型服务」分组，点选立即切换。'
                if zh else
                'Pick any category on the left to jump straight to Appearance, Floating Bar, Reminders, or Model Services.',
            ),
            (
                self.sections_stack,
                '调整本机偏好与内网模型' if zh else 'Edit preferences & intranet LLM',
                '右侧修改字号、语言、日报提醒时间或添加内网大模型（切到「模型服务」可添加多个模型并测连通性）。'
                if zh else
                'Configure font size, language, daily reminders, or intranet LLM profiles on the right.',
            ),
            (
                getattr(self, 'save_btn', None),
                '应用并保存生效' if zh else 'Apply and save changes',
                '修改完一般偏好后点右下角「应用并保存偏好」立即生效；所有配置仅保存在本机 data/ 目录。'
                if zh else
                'Click Apply preferences to save locally into your data/ folder.',
            ),
        ]
        start_guided_tour(self, steps, module_title='设置' if zh else 'Settings', language=self.language)

    def _select_section(self, index):
        if not 0 <= index < self.sections_stack.count():
            return
        self.sections_stack.setCurrentIndex(index)
        self.scroll_area = self.sections_stack.currentWidget()
        self.section_nav.blockSignals(True)
        self.section_picker.blockSignals(True)
        self.section_nav.setCurrentRow(index)
        self.section_picker.setCurrentIndex(index)
        self.section_nav.blockSignals(False)
        self.section_picker.blockSignals(False)
        self._refresh_general_save_scope_text()

    def focus_model_section(self, model_id: str = ''):
        """一键定位到「模型服务」分组，并可选高亮指定模型配置。"""
        if model_id:
            self._ai_editing_id = str(model_id)
        self._select_section(5)
        self._refresh_ai_list()
        self._schedule_ai_provider_control_fit()

    def _refresh_general_save_scope_text(self):
        if not hasattr(self, 'save_btn'):
            return
        zh = self.language == 'zh'
        model_section = self.sections_stack.currentIndex() == 5
        if model_section:
            self.save_btn.setText('保存一般偏好' if zh else 'Apply general preferences')
        else:
            self.save_btn.setText('应用并保存偏好' if zh else 'Apply preferences')

    def _set_ai_advanced_visible(self, visible):
        self.ai_advanced_host.setVisible(bool(visible))
        zh = self.language == 'zh'
        self.ai_advanced_toggle.setText(
            ('收起 Agent 与响应高级设置' if visible else '展开 Agent 与响应高级设置')
            if zh else
            ('Hide advanced Agent and response settings' if visible else
             'Show advanced Agent and response settings')
        )

    def _translate_section_navigation(self):
        labels = (
            ('外观', 'Appearance'), ('悬浮工具栏', 'Floating toolbar'),
            ('提醒与关闭', 'Reminders and closing'), ('安全与安测', 'Security'),
            ('数据库客户端', 'Database clients'), ('模型服务', 'Model services'),
        )
        index = max(0, self.sections_stack.currentIndex())
        self.section_nav.blockSignals(True)
        self.section_picker.blockSignals(True)
        self.section_nav.clear()
        self.section_picker.clear()
        for zh, en in labels:
            text = zh if self.language == 'zh' else en
            self.section_nav.addItem(text)
            self.section_picker.addItem(text)
        self.section_nav.blockSignals(False)
        self.section_picker.blockSignals(False)
        self._select_section(index)

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        set_subtitle_visible(self.subtitle, low_height)
        self._layout_sections(is_compact=mode in ('compact', 'narrow'))
        self._schedule_ai_provider_control_fit()

    def load_values(self, settings, *, reload_external: bool = True):
        settings = normalize_settings(settings)
        self._loaded_settings = deepcopy(settings)
        self._private_unlocked = bool(settings.get('private_unlocked', False))
        self.font_size.setValue(settings['font_size'])
        self.density_combo.setCurrentIndex(
            max(0, self.density_combo.findData(settings.get('ui_density', 'compact')))
        )
        self.sidebar_collapsed_check.setChecked(bool(settings.get('sidebar_collapsed', False)))
        self._ui_theme = resolve_theme_id(settings.get('ui_theme', 'calm'))
        self._refresh_theme_cards()
        self.opacity.setValue(settings['floating_opacity'])
        self.opacity_value.setText(f"{settings['floating_opacity']}%")
        self.always_on_top.setChecked(settings['floating_always_on_top'])
        self.show_on_startup.setChecked(settings['floating_show_on_startup'])
        self._floating_shortcuts = list(settings.get('floating_shortcuts') or DEFAULT_SETTINGS['floating_shortcuts'])
        self._refresh_shortcuts_summary()
        self.language_combo.setCurrentIndex(self.language_combo.findData(settings['default_language']))
        self.home_username_edit.setText(str(settings.get('home_username') or 'Lihp'))
        self.close_ask.blockSignals(True)
        self.close_default_action.blockSignals(True)
        self.close_ask.setChecked(settings['close_ask_each_time'])
        self.close_default_action.setCurrentIndex(
            self.close_default_action.findData(settings['close_default_action'])
        )
        self.close_ask.blockSignals(False)
        self.close_default_action.blockSignals(False)
        self.keep_awake_enabled.setChecked(settings['keep_awake_enabled'])
        self.keep_awake_interval.setValue(settings['keep_awake_interval_minutes'])
        index = self.copy_duration.findData(settings['copy_feedback_ms'])
        self.copy_duration.setCurrentIndex(max(index, 0))
        self.security_ssl_verify.setChecked(bool(settings.get('security_ssl_verify', True)))
        self.intranet_open.setChecked(bool(settings.get('intranet_open', False)))
        self.security_confirm_remote.setChecked(
            bool(settings.get('security_confirm_remote_request', True))
        )
        self._security_prod_host_hints = list(
            settings.get('security_prod_host_hints')
            or DEFAULT_SETTINGS.get('security_prod_host_hints')
            or []
        )
        self._load_oracle_values(settings)
        self._load_oceanbase_values(settings)
        if reload_external:
            self._load_reminder_values()
            self._load_ai_local_values()
        self._refresh_close_behavior_hint()

    def _export_diagnostics(self):
        import os
        from datetime import datetime
        from ui.confirm_dialog import confirm_action, show_info, show_warning
        from tools.app_logging import get_logger
        from tools.diagnostics_bundle import DiagnosticsError, build_bundle, collect_manifest
        from tools.dialog_paths import get_dialog_save_path, remember_dialog_path
        zh = self.language == 'zh'
        manifest = collect_manifest()
        included = '\n'.join(f'• {item}' for item in manifest.get('included') or [])
        excluded = '\n'.join(f'• {item}' for item in manifest.get('excluded') or [])
        title = '导出诊断包' if zh else 'Export diagnostics'
        preview = (
            f'将打包：\n{included}\n\n不会打包：\n{excluded}'
            if zh else
            f'Will include:\n{included}\n\nWill not include:\n{excluded}'
        )
        if not confirm_action(self, title, preview, confirm_text='导出', danger=False):
            return
        filename = 'PengToolsHub-diag-' + datetime.now().strftime('%Y%m%d-%H%M') + '.zip'
        start = get_dialog_save_path('diagnostics_bundle', filename)
        path, _chosen = get_save_file_name(
            self, title, start,
            'Zip (*.zip)' if zh else 'Zip (*.zip)',
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('diagnostics_bundle', path)
        logger = get_logger('pengtools.diag')
        try:
            build_bundle(path)
        except DiagnosticsError as exc:
            self.diag_export_status.setText(str(exc))
            show_warning(self, title, str(exc))
            logger.warning('诊断包导出失败 %s', os.path.basename(path))
            return
        saved = f'已保存到 {path}' if zh else f'Saved to {path}'
        self.diag_export_status.setText(saved)
        logger.info('诊断包已导出 %s', os.path.basename(path))
        show_info(self, title, saved)

    def _export_connections_bundle(self, default_categories=None):
        from ui.connection_transfer_dialog import open_export_connections_dialog
        zh = self.language == 'zh'
        summary = open_export_connections_dialog(
            self,
            language=self.language,
            default_categories=default_categories,
        )
        if not summary:
            return
        total = sum(int(v) for v in (summary.get('counts') or {}).values())
        mode_tag = (
            ('口令加密包' if summary.get('mode') == 'encrypted' else '脱敏包')
            if zh else
            ('encrypted' if summary.get('mode') == 'encrypted' else 'sanitized')
        )
        msg = (
            f'已导出 {total} 项连接（{mode_tag}）到 {os.path.basename(summary.get("path") or "")}'
            if zh else
            f'Exported {total} connection(s) ({mode_tag}) to {os.path.basename(summary.get("path") or "")}'
        )
        if default_categories == ('models',) and hasattr(self, 'ai_status'):
            self.ai_status.setText(msg)
        if hasattr(self, 'conn_transfer_status'):
            self.conn_transfer_status.setText(msg)

    def _import_connections_bundle(self, preferred_categories=None):
        from ui.connection_transfer_dialog import open_import_connections_dialog
        zh = self.language == 'zh'
        result = open_import_connections_dialog(
            self,
            language=self.language,
            preferred_categories=preferred_categories,
        )
        if result is None:
            return
        changed = set(result.changed_categories)
        if 'models' in changed:
            self._refresh_ai_list()
            if hasattr(self, '_refresh_briefing_model_combo'):
                try:
                    self._refresh_briefing_model_combo()
                except Exception:
                    pass
        if changed:
            self.connections_imported.emit(changed)
        msg = (
            f'已导入 {result.total_imported} 项连接（跳过 {result.total_skipped} 项）'
            if zh else
            f'Imported {result.total_imported} connection(s) (skipped {result.total_skipped})'
        )
        if result.total_failed:
            msg += f'，未完成 {result.total_failed} 项' if zh else f', {result.total_failed} incomplete'
        if preferred_categories == ('models',) and hasattr(self, 'ai_status'):
            self.ai_status.setText(msg)
        if hasattr(self, 'conn_transfer_status'):
            self.conn_transfer_status.setText(msg)

    def _load_oracle_values(self, settings):
        mode = str(settings.get('oracle_client_mode') or 'auto')
        index = self.oracle_mode.findData(mode)
        self.oracle_mode.setCurrentIndex(index if index >= 0 else 0)
        home = str(settings.get('oracle_home') or settings.get('oracle_client_lib_dir') or '')
        self.oracle_home.setText(home)
        self.oracle_oci.setText(str(settings.get('oracle_oci_lib') or ''))
        self._refresh_oracle_status()

    def _browse_oceanbase_agent_jar(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        zh = self.language == 'zh'
        start = get_dialog_start_dir('oceanbase_agent_jar', self.oceanbase_agent_jar.text().strip())
        path, _filter = get_open_file_name(
            self,
            '导入 OceanBase Java Agent' if zh else 'Import OceanBase Java Agent',
            start,
            'Java Agent (*.jar);;所有文件 (*.*)' if zh else 'Java Agent (*.jar);;All (*.*)',
            language=self.language,
        )
        if path:
            remember_dialog_path('oceanbase_agent_jar', path)
            self.oceanbase_agent_jar.setText(path)
            self._refresh_oceanbase_status()

    def _browse_oceanbase_java(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        zh = self.language == 'zh'
        start = get_dialog_start_dir('oceanbase_java', self.oceanbase_java_bin.text().strip())
        path, _filter = get_open_file_name(
            self,
            '选择 Java 21 的 java.exe' if zh else 'Choose Java 21 java.exe',
            start,
            'java.exe (java.exe);;可执行文件 (*.exe);;所有文件 (*.*)' if zh else 'java.exe;;All (*.*)',
            language=self.language,
        )
        if path:
            remember_dialog_path('oceanbase_java', path)
            self.oceanbase_java_bin.setText(path)
            self._refresh_oceanbase_status()

    def _browse_oracle_home(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        zh = self.language == 'zh'
        start = get_dialog_start_dir('oracle_home', self.oracle_home.text().strip())
        path = get_existing_directory(
            self, '选择 Oracle 主目录' if zh else 'Oracle home folder',
            start,
            language=self.language,
        )
        if path:
            remember_dialog_path('oracle_home', path, is_directory=True)
            self.oracle_home.setText(path)
            self._refresh_oracle_status()

    def _browse_oracle_oci(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        zh = self.language == 'zh'
        start = get_dialog_start_dir('oracle_oci', self.oracle_oci.text().strip() or self.oracle_home.text().strip())
        path, _filter = get_open_file_name(
            self,
            '选择 oci.dll' if zh else 'Choose oci.dll',
            start,
            'OCI 库 (oci.dll);;DLL (*.dll);;所有文件 (*.*)' if zh else 'OCI library (oci.dll);;DLL (*.dll);;All (*.*)',
            language=self.language,
        )
        if path:
            remember_dialog_path('oracle_oci', path)
            self.oracle_oci.setText(path)
            self._refresh_oracle_status()

    def _refresh_oracle_status(self):
        from tools.oracle_runtime import diagnose_instant_client
        zh = self.language == 'zh'
        home = self.oracle_home.text().strip()
        oci = self.oracle_oci.text().strip()
        if not home and not oci:
            self.oracle_status.setText(
                'Thin 可不填。Thick 请指定 Oracle 主目录，并选择 oci.dll 文件。'
                if zh else
                'Thin can skip this. Thick needs Oracle home and oci.dll.'
            )
            return
        diag = diagnose_instant_client(home, home=home, oci_lib=oci)
        self.oracle_status.setText(str(diag.get('hint') or ''))

    def _diagnose_oracle_client(self):
        self._refresh_oracle_status()

    def _oceanbase_driver_value(self) -> str:
        combo = self.oceanbase_driver
        text = combo.currentText().strip()
        if combo.count() == 0:
            return text
        if combo.currentIndex() == 0 and combo.itemData(0) in ('', None) and (
            not text or text == combo.itemText(0)
        ):
            return ''
        return text

    def _load_oceanbase_values(self, settings):
        self._fill_oceanbase_drivers(str(settings.get('oceanbase_odbc_driver') or '').strip())
        jar = str(settings.get('oceanbase_agent_jar') or '').strip()
        if not jar:
            from tools.dbx_oceanbase_agent import suggested_agent_jar
            jar = suggested_agent_jar()
        self.oceanbase_agent_jar.setText(jar)
        self.oceanbase_java_bin.setText(str(settings.get('oceanbase_java_bin') or '').strip())
        self._refresh_oceanbase_status()

    def _refresh_oceanbase_drivers(self):
        self._fill_oceanbase_drivers(self._oceanbase_driver_value())

    def _fill_oceanbase_drivers(self, selected: str = ''):
        from tools.db_connect import installed_odbc_drivers
        zh = self.language == 'zh'
        auto = '自动（OceanBase ODBC 2.0 Driver）' if zh else 'Auto (OceanBase ODBC 2.0 Driver)'
        drivers = installed_odbc_drivers()
        self.oceanbase_driver.blockSignals(True)
        self.oceanbase_driver.clear()
        self.oceanbase_driver.addItem(auto, '')
        for name in drivers:
            self.oceanbase_driver.addItem(name, name)
        if selected:
            index = self.oceanbase_driver.findData(selected)
            if index >= 0:
                self.oceanbase_driver.setCurrentIndex(index)
            else:
                self.oceanbase_driver.setEditText(selected)
        else:
            self.oceanbase_driver.setCurrentIndex(0)
        self.oceanbase_driver.blockSignals(False)
        self._refresh_oceanbase_status(drivers)

    def _refresh_oceanbase_status(self, drivers: list[str] | None = None):
        from tools.db_connect import installed_odbc_drivers
        zh = self.language == 'zh'
        if drivers is None:
            drivers = installed_odbc_drivers()
        selected = self._oceanbase_driver_value()
        if not selected:
            if 'OceanBase ODBC 2.0 Driver' in drivers:
                text = '未指定时将使用已安装的 OceanBase ODBC 2.0 Driver。' if zh else 'Auto will use the installed OceanBase ODBC 2.0 Driver.'
            elif drivers:
                text = '没有找到默认驱动名。请从列表选择实际安装的 OceanBase ODBC 驱动。' if zh else 'The default driver name is not installed. Pick the installed OceanBase ODBC driver.'
            else:
                text = '当前进程看不到 ODBC 驱动。请先安装 OceanBase Connector/ODBC，再点刷新。' if zh else 'No ODBC drivers are visible. Install OceanBase Connector/ODBC, then refresh.'
        elif selected in drivers:
            text = f'将使用：{selected}' if zh else f'Will use: {selected}'
        else:
            text = f'系统 ODBC 中没有「{selected}」。请安装该驱动或改选列表中的名称。' if zh else f'ODBC has no driver named "{selected}".'
        from tools.dbx_oceanbase_agent import describe_agent_status
        agent_text = describe_agent_status(
            self.oceanbase_agent_jar.text().strip(),
            self.oceanbase_java_bin.text().strip(),
        )
        self.oceanbase_status.setText(agent_text + '\n' + text)

    def _load_reminder_values(self):
        """从磁盘重载提醒控件，与日报模块共用 daily_report_settings.json。"""
        try:
            from tools.daily_reports import DEFAULT_REMINDER, load_reminder_settings
            from PyQt6.QtCore import QTime
            reminder = load_reminder_settings()
            default_time = str(DEFAULT_REMINDER.get('time') or '17:30')
            self.reminder_enabled.blockSignals(True)
            self.reminder_enabled.setChecked(bool(reminder.get('enabled')))
            self.reminder_enabled.blockSignals(False)
            time_text = str(reminder.get('time') or default_time)
            if getattr(self, '_reminder_uses_timeedit', False):
                parsed = QTime.fromString(time_text, 'HH:mm')
                if not parsed.isValid():
                    parsed = QTime.fromString(default_time, 'HH:mm')
                self.reminder_time.blockSignals(True)
                self.reminder_time.setTime(parsed)
                self.reminder_time.blockSignals(False)
            else:
                try:
                    hour = int(time_text.split(':', 1)[0])
                except (TypeError, ValueError, IndexError):
                    hour = 17
                self.reminder_time.blockSignals(True)
                self.reminder_time.setValue(max(0, min(23, hour)))
                self.reminder_time.blockSignals(False)
            self.reminder_noon_enabled.blockSignals(True)
            self.reminder_noon_enabled.setChecked(bool(reminder.get('noon_enabled', False)))
            self.reminder_noon_enabled.blockSignals(False)
            noon_text = str(reminder.get('noon_time') or '12:00')
            if getattr(self, '_reminder_uses_timeedit', False):
                parsed_noon = QTime.fromString(noon_text, 'HH:mm')
                if not parsed_noon.isValid():
                    parsed_noon = QTime.fromString('12:00', 'HH:mm')
                self.reminder_noon_time.blockSignals(True)
                self.reminder_noon_time.setTime(parsed_noon)
                self.reminder_noon_time.blockSignals(False)
            else:
                try:
                    noon_hour = int(noon_text.split(':', 1)[0])
                except (TypeError, ValueError, IndexError):
                    noon_hour = 12
                self.reminder_noon_time.blockSignals(True)
                self.reminder_noon_time.setValue(max(0, min(23, noon_hour)))
                self.reminder_noon_time.blockSignals(False)
            hk_val = str(reminder.get('quick_jot_hotkey') or '')
            self.quick_jot_hotkey.blockSignals(True)
            matched_idx = self.quick_jot_hotkey.findData(hk_val)
            if matched_idx >= 0:
                self.quick_jot_hotkey.setCurrentIndex(matched_idx)
            else:
                self.quick_jot_hotkey.setEditText(hk_val)
            self.quick_jot_hotkey.blockSignals(False)
            self.quick_jot_timestamp.blockSignals(True)
            self.quick_jot_timestamp.setChecked(bool(reminder.get('quick_jot_timestamp', False)))
            self.quick_jot_timestamp.blockSignals(False)
            self._load_briefing_controls()
        except Exception:
            pass

    def reload_reminder_from_store(self):
        """进入设置页或外部改完提醒后刷新 UI。"""
        self._load_reminder_values()

    def _load_ai_local_values(self):
        try:
            from tools.intranet_llm import load_model_catalog
            catalog = load_model_catalog()
        except Exception:
            return
        self._refresh_ai_list(catalog)

    def _refresh_ai_list(self, catalog=None):
        from tools.intranet_llm import get_active_item, load_model_catalog
        data = catalog if isinstance(catalog, dict) else load_model_catalog()
        current = self._ai_editing_id or str(data.get('active_model_id') or '')
        self._ai_loading = True
        self.ai_list.blockSignals(True)
        self.ai_list.clear()
        for item in data.get('items') or []:
            mark = '★ ' if item.get('id') == data.get('active_model_id') else ''
            label = f"{mark}{item.get('name') or ''} · {item.get('model') or ''}"
            row = QListWidgetItem(label)
            row.setToolTip(label)
            row.setData(Qt.ItemDataRole.UserRole, item)
            self.ai_list.addItem(row)
            if item.get('id') == current:
                self.ai_list.setCurrentItem(row)
        if self.ai_list.count() and self.ai_list.currentItem() is None:
            self.ai_list.setCurrentRow(0)
        self.ai_list.blockSignals(False)
        # One empty/single-row selector should not dominate the first viewport;
        # multiple configurations retain a bounded, scrollable list.
        self.ai_list.setFixedHeight(72 if self.ai_list.count() <= 1 else 110)
        self._ai_loading = False
        row = self.ai_list.currentItem()
        if row is not None:
            self._fill_ai_form(row.data(Qt.ItemDataRole.UserRole) or {})
        else:
            self._fill_ai_form(get_active_item(data))
        self._refresh_briefing_model_combo()

    def _fill_ai_form(self, cfg):
        from tools.intranet_llm import (
            DEFAULT_AGENT_DEADLINE_SECONDS,
            DEFAULT_AGENT_MAX_RAW_BUFFER_BYTES,
            DEFAULT_AGENT_MAX_REASONING_BYTES,
            DEFAULT_AGENT_MAX_TEXT_BYTES,
            DEFAULT_AGENT_MAX_TOOL_ARGUMENT_BYTES,
            normalize_agent_capability,
            normalize_agent_reasoning_fields,
            normalize_ai_local,
        )
        cfg = cfg if isinstance(cfg, dict) else {}
        cfg = normalize_ai_local(cfg)
        provider = cfg.get('provider', 'intranet')
        self._ai_original_provider = provider
        self._ai_display_provider = provider
        self._ai_editing_id = str(cfg.get('id') or '')
        self.ai_name.setText(str(cfg.get('name') or ''))
        self.ai_enabled.setChecked(bool(cfg.get('enabled')))
        self.ai_provider.blockSignals(True)
        self.ai_provider.clear()
        self.ai_provider.addItem('内网兼容服务' if self.language == 'zh' else 'Intranet-compatible service', 'intranet')
        self.ai_provider.addItem('DeepSeek', 'deepseek')
        provider_index = self.ai_provider.findData(provider)
        if provider_index < 0:
            self.ai_provider.addItem(
                f'不支持的服务商：{provider}' if self.language == 'zh' else f'Unsupported provider: {provider}',
                provider,
            )
            provider_index = self.ai_provider.count() - 1
        self.ai_provider.setCurrentIndex(provider_index)
        self.ai_provider.blockSignals(False)
        self.ai_protocol.blockSignals(True)
        self.ai_protocol.setCurrentIndex(max(0, self.ai_protocol.findData(cfg.get('api_protocol') or 'openai')))
        self.ai_protocol.blockSignals(False)
        self._schedule_ai_provider_control_fit()
        capability = normalize_agent_capability(
            cfg.get('agent_capability', cfg.get('capability', cfg.get('agent_mode')))
        )
        capability_index = self.ai_agent_capability.findData(capability)
        self.ai_agent_capability.setCurrentIndex(capability_index if capability_index >= 0 else 0)
        from tools.agent_core.token_estimator import format_token_count, normalize_context_window_tokens
        ctx_win = normalize_context_window_tokens(cfg.get('context_window_tokens', cfg.get('max_context_tokens', 0)))
        ctx_idx = self.ai_context_window.findData(ctx_win)
        if ctx_idx < 0 and ctx_win > 0:
            self.ai_context_window.addItem(f'{format_token_count(ctx_win, exact_round=True)} tokens', ctx_win)
            ctx_idx = self.ai_context_window.count() - 1
        self.ai_context_window.setCurrentIndex(ctx_idx if ctx_idx >= 0 else 0)
        reasoning_fields = normalize_agent_reasoning_fields(
            cfg.get('agent_reasoning_fields', cfg.get('reasoning_fields', ()))
        )
        self.ai_agent_reasoning_fields.setText(', '.join(reasoning_fields))
        try:
            deadline = max(1, min(600, round(float(cfg.get('agent_deadline_seconds', DEFAULT_AGENT_DEADLINE_SECONDS)))))
        except (TypeError, ValueError, OverflowError):
            deadline = DEFAULT_AGENT_DEADLINE_SECONDS
        self.ai_agent_deadline_seconds.setValue(deadline)
        self.ai_agent_max_turn_seconds.setValue(round(float(cfg.get('agent_max_turn_seconds', 600))))
        buffer_defaults = (
            (self.ai_agent_max_reasoning_bytes, cfg.get('agent_max_reasoning_bytes', DEFAULT_AGENT_MAX_REASONING_BYTES)),
            (self.ai_agent_max_text_bytes, cfg.get('agent_max_text_bytes', DEFAULT_AGENT_MAX_TEXT_BYTES)),
            (self.ai_agent_max_tool_argument_bytes, cfg.get('agent_max_tool_argument_bytes', DEFAULT_AGENT_MAX_TOOL_ARGUMENT_BYTES)),
            (self.ai_agent_max_raw_buffer_bytes, cfg.get('agent_max_raw_buffer_bytes', DEFAULT_AGENT_MAX_RAW_BUFFER_BYTES)),
        )
        for combo, value in buffer_defaults:
            index = combo.findData(value)
            if index < 0:
                try:
                    numeric = int(value)
                except (TypeError, ValueError):
                    numeric = int(combo.itemData(0) or 0)
                # A hand-edited legacy value may sit between the visible
                # presets; keep it visible without inventing a capability.
                if numeric > 0:
                    label = f'{numeric // 1024} KiB' if numeric % 1024 == 0 else f'{numeric} B'
                    combo.insertItem(0, label, numeric)
                    index = 0
            combo.setCurrentIndex(index if index >= 0 else 0)
        self.ai_base_url.setText(str(cfg.get('base_url') or ''))
        self._ai_available_models = [str(name) for name in (cfg.get('available_models') or []) if str(name).strip()]
        self.ai_model.setText(str(cfg.get('model') or ''))
        self._schedule_ai_provider_control_fit()
        # Unknown providers must fail before touching stored credentials. A
        # DeepSeek profile with TLS disabled is also displayed as blocked and
        # never decrypts its key into the form.
        can_show_token = provider in ('intranet', 'deepseek') and (
            provider != 'deepseek' or type(cfg.get('ssl_verify', True)) is bool and cfg.get('ssl_verify', True) is True
        )
        self.ai_token_row.load(cfg.get('token'), allow_reveal=can_show_token)
        self.ai_app_tag.setText(str(cfg.get('app_tag') or ''))
        self.ai_timeout.setValue(int(cfg.get('timeout_seconds') or 120))
        ssl_value = cfg.get('ssl_verify', True)
        self.ai_ssl_verify.setChecked(
            ssl_value is True if provider == 'deepseek' else bool(ssl_value)
        )
        self.ai_supports_vision.setChecked(bool(cfg.get('supports_vision', False)))
        self._reload_harness_projects(str(cfg.get('project_id') or '').strip())
        self._refresh_ai_provider_surface()
        zh = self.language == 'zh'
        if provider not in ('intranet', 'deepseek'):
            self.ai_status.setText('该模型服务商无法识别。请先修正配置后再保存。' if zh else 'Unknown provider. Correct this profile before saving.')
        elif provider == 'deepseek' and (
            type(ssl_value) is not bool or ssl_value is not True
        ):
            self.ai_status.setText('DeepSeek 必须启用 TLS 证书校验。请明确勾选后再保存或探测。' if zh else 'DeepSeek requires TLS certificate verification. Check it explicitly before saving or probing.')
        elif cfg.get('enabled') and cfg.get('base_url'):
            self.ai_status.setText('已保存，可点探测检查连通' if zh else 'Saved. Probe to verify.')
        else:
            self.ai_status.setText(
                '默认关闭。启用后填写内网 URL 再探测。' if zh and provider == 'intranet' else
                '默认关闭。API Key 只会在本机手动输入；启用前确认目标。' if zh else
                'Off by default. Enter the intranet URL before probing.' if provider == 'intranet' else
                'Off by default. Enter the API key locally and review the endpoint before enabling.'
            )


    def _on_ai_provider_changed(self, _index=None):
        if self._ai_loading:
            return
        selected_provider = self.ai_provider.currentData()
        if selected_provider == self._ai_display_provider:
            self._refresh_ai_provider_surface()
            return
        previous_provider = self._ai_display_provider
        # A provider change starts a credential-isolated draft. The backend
        # repeats this rule so non-UI callers cannot copy an old token across.
        self.ai_token_row.load()
        self.ai_enabled.setChecked(False)
        self.ai_agent_capability.setCurrentIndex(max(0, self.ai_agent_capability.findData('unknown')))
        self.ai_app_tag.clear()
        if selected_provider == 'deepseek':
            self.ai_base_url.setText('https://api.deepseek.com')
            self.ai_ssl_verify.setChecked(True)
            self.ai_protocol.setCurrentIndex(max(0, self.ai_protocol.findData('openai')))
        elif selected_provider == 'intranet':
            from tools.intranet_llm import INTRANET_DEFAULT_BASE_URL
            self.ai_base_url.setText(INTRANET_DEFAULT_BASE_URL)
        if selected_provider in ('intranet', 'deepseek'):
            # Model IDs and probed model lists belong to one provider. Start a
            # provider switch with its documented suggestion, never a stale ID.
            from tools.intranet_llm import INTRANET_DEFAULT_BASE_URL, INTRANET_DEFAULT_MODEL
            default_model = 'deepseek-flash' if selected_provider == 'deepseek' else INTRANET_DEFAULT_MODEL
            self.ai_model.setText(default_model)
            self._ai_available_models = [default_model]
            if selected_provider == 'intranet' and not self.ai_base_url.text().strip():
                self.ai_base_url.setText(INTRANET_DEFAULT_BASE_URL)
            self._schedule_ai_provider_control_fit()
        self._ai_display_provider = selected_provider
        self._refresh_ai_provider_surface()

    def _refresh_ai_provider_surface(self):
        provider = self.ai_provider.currentData() if hasattr(self, 'ai_provider') else 'intranet'
        zh = self.language == 'zh'
        deepseek = provider == 'deepseek'
        anthropic = not deepseek and self.ai_protocol.currentData() == 'anthropic'
        self.ai_protocol.setEnabled(not deepseek)
        self.ai_base_url.setPlaceholderText(
            'https://api.deepseek.com 或 /v1' if deepseek else
            'http://192.0.2.10:13458' if anthropic else 'http://192.0.2.10:18002/v1'
        )
        self.ai_model.setPlaceholderText('deepseek-flash' if deepseek else 'qwen3.8')
        self.ai_enabled.setText(
            ('允许访问 DeepSeek 官方 API' if zh else 'Allow requests to the official DeepSeek API')
            if deepseek else
            ('允许访问已配置的内网 Base URL' if zh else 'Allow the configured intranet URL')
        )
        self.ai_ssl_verify.setText(
            ('必需：始终验证证书' if zh else 'Required: always verify certificates')
            if deepseek else
            ('校验（内网自签可关）' if zh else 'Verify (off for self-signed)')
        )
        self.ai_ssl_verify.setEnabled(True)
        self.ai_ssl_verify.setToolTip(
            'DeepSeek 必须保持勾选；取消后保存和请求都会被拒绝。' if zh else
            'DeepSeek requires this to stay checked; saving and requests are blocked if it is off.'
        )
        self.ai_app_tag.setEnabled(not deepseek)
        self.ai_base_url_label.setText('Base URL' if zh else 'Base URL')

    def _on_ai_item_changed(self, current, _previous=None):
        if self._ai_loading or current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole) or {}
        self._fill_ai_form(data)

    def _model_names_for_save(self) -> list[str]:
        model = self.ai_model.text().strip()
        names = []
        for name in getattr(self, '_ai_available_models', None) or []:
            text = str(name or '').strip()
            if text and text not in names:
                names.append(text)
        if model and model not in names:
            names.insert(0, model)
        return names

    def _on_ai_stepper_invalid(self, stepper, label, raw_text: str):
        zh = self.language == 'zh'
        name = (label.text() or '').strip() or ('超时' if zh else 'Timeout')
        msg = (
            f'「{name}」输入无效（{raw_text}），仅支持 {stepper._min}–{stepper._max} 的整数，已重置为 {stepper._min} 秒。'
            if zh else
            f'Invalid input "{raw_text}" for {name}. Enter an integer between {stepper._min} and {stepper._max}; reset to {stepper._min} s.'
        )
        self.ai_status.setText(msg)

    def _validate_ai_timeout_steppers(self):
        zh = self.language == 'zh'
        for stepper, label in (
            (self.ai_timeout, self.ai_timeout_label),
            (self.ai_agent_deadline_seconds, self.ai_agent_deadline_seconds_label),
            (self.ai_agent_max_turn_seconds, self.ai_agent_max_turn_seconds_label),
        ):
            if stepper.has_invalid_text():
                name = (label.text() or '').strip() or ('超时' if zh else 'Timeout')
                raw = stepper.edit.text().strip()
                raise ValueError(
                    f'「{name}」输入无效（{raw}），请输入 {stepper._min}–{stepper._max} 之间的整数。'
                    if zh else
                    f'Invalid input "{raw}" for {name}. Enter an integer between {stepper._min} and {stepper._max}.'
                )

    def _ai_cfg_from_ui(self):
        self._validate_ai_timeout_steppers()
        from tools.intranet_llm import (
            encrypt_token,
            normalize_agent_capability,
            normalize_agent_reasoning_fields,
            normalize_model_item,
        )
        token_action = self._ai_token_action()
        token = ''
        if token_action == 'replace':
            token = encrypt_token(self.ai_token_row.edit.text())
        elif token_action == 'preserve':
            token = self.ai_token_row.stored
        payload = {
            'id': self._ai_editing_id,
            'name': self.ai_name.text().strip() or '未命名配置',
            'provider': self.ai_provider.currentData() or 'intranet',
            'api_protocol': self.ai_protocol.currentData() or 'openai',
            'enabled': self.ai_enabled.isChecked(),
            'agent_capability': normalize_agent_capability(self.ai_agent_capability.currentData()),
            'context_window_tokens': int(self.ai_context_window.currentData() or 0),
            'agent_reasoning_fields': normalize_agent_reasoning_fields(
                self.ai_agent_reasoning_fields.text().split(',')
            ),
            'agent_deadline_seconds': self.ai_agent_deadline_seconds.value(),
            'agent_max_turn_seconds': self.ai_agent_max_turn_seconds.value(),
            'agent_max_reasoning_bytes': self.ai_agent_max_reasoning_bytes.currentData(),
            'agent_max_text_bytes': self.ai_agent_max_text_bytes.currentData(),
            'agent_max_tool_argument_bytes': self.ai_agent_max_tool_argument_bytes.currentData(),
            'agent_max_raw_buffer_bytes': self.ai_agent_max_raw_buffer_bytes.currentData(),
            'base_url': self.ai_base_url.text().strip(),
            'model': self.ai_model.text().strip(),
            'available_models': self._model_names_for_save(),
            'timeout_seconds': self.ai_timeout.value(),
            'ssl_verify': self.ai_ssl_verify.isChecked(),
            'supports_vision': self.ai_supports_vision.isChecked(),
            'token': token,
            'app_tag': self.ai_app_tag.text().strip(),
            'project_id': str(self.ai_project.currentData() or '').strip(),
        }
        return normalize_model_item(payload)

    def _import_claude_code_config(self):
        """读取本机 Claude Code 配置，生成/更新一条 Anthropic 协议的模型配置。"""
        from tools.claude_code_import import (
            ClaudeCodeImportError,
            find_profiles,
            profile_from_file,
            to_model_item,
        )
        from tools.intranet_llm import (
            IntranetLlmError,
            encrypt_token,
            load_model_catalog,
            upsert_model_item,
        )
        zh = self.language == 'zh'
        profiles = find_profiles()
        profile = next((item for item in profiles if item.token), profiles[0] if profiles else None)
        if profile is None:
            path, _filter = get_open_file_name(
                self,
                '选择 Claude Code 配置（settings.json）' if zh else 'Choose Claude Code settings.json',
                os.environ.get('APPDATA') or os.path.expanduser('~'),
                'JSON (*.json);;All files (*)',
                language=self.language,
            )
            if not path:
                return
            try:
                profile = profile_from_file(path)
            except (OSError, ClaudeCodeImportError) as exc:
                self.ai_status.setText(str(exc))
                return
            if profile is None:
                self.ai_status.setText(
                    '该文件中没有 ANTHROPIC_BASE_URL 配置' if zh else 'No ANTHROPIC_BASE_URL in that file'
                )
                return
        rows = list(load_model_catalog().get('items') or [])
        existing = next((
            row for row in rows
            if row.get('api_protocol') == 'anthropic'
            and str(row.get('base_url') or '').rstrip('/') == profile.base_url
            and str(row.get('model') or '') == profile.model
        ), None)
        name = str(existing.get('name') or '') if existing else ''
        if not name:
            base_name = f'{profile.model or "内网模型"}（Claude Code 导入）'
            taken = {str(row.get('name') or '') for row in rows}
            name, n = base_name, 2
            while name in taken:
                name, n = f'{base_name} {n}', n + 1
        item = to_model_item(
            profile,
            encrypted_token=encrypt_token(profile.token) if profile.token else '',
            existing_id=str(existing.get('id') or '') if existing else '',
            name=name,
        )
        try:
            saved = upsert_model_item(
                item, make_active=True, token_action='replace' if profile.token else 'preserve',
            )
        except IntranetLlmError as exc:
            self.ai_status.setText(str(exc))
            return
        self._ai_editing_id = str(saved.get('id') or '')
        from tools.llm_health import clear_model_health
        clear_model_health(self._ai_editing_id or None)
        self._refresh_ai_list()
        self.models_changed.emit()
        if zh:
            token_note = 'Token 已加密保存在本机' if profile.token else '配置中没有 Token，请手动填写'
            self.ai_status.setText(
                f'已从 {profile.source_label} 导入「{saved.get("name")}」并设为默认；{token_note}。可点探测检查连通。'
            )
        else:
            token_note = 'token encrypted on this computer' if profile.token else 'no token found; enter it manually'
            self.ai_status.setText(
                f'Imported "{saved.get("name")}" from {profile.source_label} as default; {token_note}. Probe to verify.'
            )

    def _ai_token_action(self, *, new_profile: bool = False) -> str:
        """Return explicit credential intent; never infer replacement from copied text."""
        action = self.ai_token_row.action()
        if action != 'keep':
            return action
        if new_profile or self.ai_provider.currentData() != self._ai_original_provider:
            return 'clear'
        return 'preserve'

    def _reload_harness_projects(self, current: str = ''):
        from tools.harness_project import list_projects
        zh = self.language == 'zh'
        self.ai_project.blockSignals(True)
        self.ai_project.clear()
        self.ai_project.addItem('不绑定项目（通用模式）' if zh else 'No project (generic)', '')
        for item in list_projects():
            self.ai_project.addItem(str(item.get('name') or item.get('id')), item.get('id'))
        wanted = str(current or '').strip()
        index = self.ai_project.findData(wanted)
        if index < 0 and wanted:
            # Preserve an explicit legacy/missing project_id instead of silently resetting to generic.
            missing_label = (
                f'⚠️ 未知项目配置（已失效）：{wanted}'
                if zh else
                f'⚠️ Unknown/missing project profile: {wanted}'
            )
            self.ai_project.addItem(missing_label, wanted)
            index = self.ai_project.count() - 1
        self.ai_project.setCurrentIndex(index if index >= 0 else 0)
        self.ai_project.blockSignals(False)

    def _install_harness_skill(self):
        from ui.confirm_dialog import show_error, show_success
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        zh = self.language == 'zh'
        start = get_dialog_start_dir('harness_skill_md')
        path, _filter = get_open_file_name(
            self, '安装技能' if zh else 'Install skill', start, 'Markdown (*.md)',
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('harness_skill_md', path)
        try:
            from tools.harness_project import install_skill
            dest = install_skill(path)
            show_success(self, 'PTools Harness', f'已安装到 {dest}' if zh else f'Installed: {dest}')
        except Exception as exc:
            show_error(self, 'PTools Harness', str(exc))

    def _scan_project_tables(self):
        from ui.confirm_dialog import show_error, show_success
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        zh = self.language == 'zh'
        start = get_dialog_start_dir('harness_xml_folder')
        folder = get_existing_directory(
            self, '选择含表名的 XML 目录（可选）' if zh else 'Pick XML folder (optional)',
            start,
            language=self.language,
        )
        if not folder:
            return
        remember_dialog_path('harness_xml_folder', folder, is_directory=True)
        try:
            from tools.harness_project import save_project_tables, scan_mybatis_tables
            tables = scan_mybatis_tables(folder)
            pid = str(self.ai_project.currentData() or '').strip()
            if not pid:
                show_error(
                    self,
                    'PTools Harness',
                    '请先在上方选择具体项目包，再扫描表名写入。' if zh else 'Select a target project pack before scanning table names.',
                )
                return
            save_project_tables(pid, tables)
            show_success(
                self, 'PTools Harness',
                f'已提取 {len(tables)} 张表，写入本机项目包（不扫描 Java / 不建图谱）。'
                if zh else
                f'Saved {len(tables)} table name(s) to the local project pack.',
            )
        except Exception as exc:
            show_error(self, 'PTools Harness', str(exc))

    def _save_intranet_model(self):
        from ui.confirm_dialog import show_error
        zh = self.language == 'zh'
        if self._ai_save_in_progress or self._settings_save_in_progress or self._reminder_save_in_progress:
            return
        try:
            pending_cfg = self._ai_cfg_from_ui()
        except Exception as exc:
            self.ai_status.setText(str(exc))
            show_error(self, '模型服务' if zh else 'Model service', str(exc))
            return
        self._ai_save_in_progress = True
        self._disable_save_actions()
        self._save_feedback_source = 'ai'
        self._pending_ai_save = (deepcopy(pending_cfg), self._ai_token_action())
        self._set_inline_save_status('正在保存模型配置…' if zh else 'Saving model profile…', tone='busy')
        self._save_loading.start_busy(
            '正在保存内网模型…' if zh else 'Saving intranet model…',
            immediate=True,
        )
        self._save_loading.repaint()
        QTimer.singleShot(40, self._commit_intranet_model_save)

    def _commit_intranet_model_save(self):
        from ui.confirm_dialog import show_error, show_success
        zh = self.language == 'zh'
        if not self._ai_save_in_progress:
            return
        try:
            from tools.intranet_llm import (
                canonical_base_url,
                provider_for_config,
                upsert_model_item,
                validate_profile_base_url,
            )
            cfg, token_action = self._pending_ai_save
            provider = provider_for_config(cfg)
            if cfg.get('enabled') or cfg.get('base_url'):
                cfg['base_url'] = canonical_base_url(cfg.get('base_url') or '', provider=provider)
            elif provider == 'deepseek':
                # A saved-but-disabled DeepSeek profile still gets the exact
                # official endpoint so the user can see what will be probed.
                cfg['base_url'] = validate_profile_base_url('https://api.deepseek.com', provider)
            saved = upsert_model_item(cfg, token_action=token_action)
            self._ai_editing_id = saved.get('id')
            self._ai_original_provider = saved.get('provider', 'intranet')
            from tools.llm_health import clear_model_health
            clear_model_health(saved)
            if saved.get('base_url'):
                self.ai_base_url.setText(saved['base_url'])
            self._refresh_ai_list()
            self.models_changed.emit()
            self.ai_status.setText('已保存' if zh else 'Saved')
            self._ai_save_in_progress = False
            self._restore_save_actions()
            self._save_feedback_source = None
            self._pending_ai_save = None
            self._save_loading.finish('模型已保存' if zh else 'Model saved')
            self._set_inline_save_status('模型配置已保存' if zh else 'Model profile saved', tone='ok')
            show_success(self, '模型服务' if zh else 'Model service', '已写入 data/ai_local.json' if zh else 'Saved to data/ai_local.json')
        except Exception as exc:
            self.ai_status.setText(str(exc))
            self._ai_save_in_progress = False
            self._restore_save_actions()
            self._save_feedback_source = None
            self._pending_ai_save = None
            self._save_loading.fail(str(exc))
            self._set_inline_save_status(str(exc), tone='err')
            show_error(self, '模型服务' if zh else 'Model service', str(exc))

    def _new_model_config(self):
        from tools.intranet_llm import upsert_model_item
        import uuid
        from tools.intranet_llm import INTRANET_DEFAULT_BASE_URL, INTRANET_DEFAULT_MODEL
        item = upsert_model_item({
            'name': f'新配置 {uuid.uuid4().hex[:6]}',
            'provider': 'intranet',
            'enabled': True,
            'base_url': INTRANET_DEFAULT_BASE_URL,
            'model': INTRANET_DEFAULT_MODEL,
            'available_models': [INTRANET_DEFAULT_MODEL],
        })
        self._ai_editing_id = item.get('id')
        self._refresh_ai_list()
        self.models_changed.emit()

    def _copy_model_config(self):
        from tools.intranet_llm import upsert_model_item
        cfg = self._ai_cfg_from_ui()
        cfg['id'] = ''
        cfg['name'] = (cfg.get('name') or '配置') + ' 副本'
        saved = upsert_model_item(cfg, token_action=self._ai_token_action(new_profile=True))
        self._ai_editing_id = saved.get('id')
        self._refresh_ai_list()
        self.models_changed.emit()

    def _delete_model_config(self):
        from tools.intranet_llm import delete_model_item
        from tools.llm_health import clear_model_health
        from ui.confirm_dialog import confirm_action
        zh = self.language == 'zh'
        if not self._ai_editing_id:
            return
        if not confirm_action(self, '模型服务' if zh else 'Model service', '删除该模型配置？' if zh else 'Delete this model config?', confirm_text='删除' if zh else 'Delete', danger=True):
            return
        deleted_id = self._ai_editing_id
        delete_model_item(deleted_id)
        clear_model_health(deleted_id)
        self._ai_editing_id = ''
        self._refresh_ai_list()
        self.models_changed.emit()

    def _set_default_model_config(self):
        from tools.intranet_llm import set_active_model
        if self._ai_editing_id:
            set_active_model(self._ai_editing_id)
            self._refresh_ai_list()
            self.models_changed.emit()

    def _probe_intranet_model(self):
        from ui.confirm_dialog import show_error
        zh = self.language == 'zh'
        try:
            from tools.intranet_llm import (
                DEEPSEEK_DEFAULT_MODEL,
                canonical_base_url,
                provider_for_config,
            )
            cfg = self._ai_cfg_from_ui()
            provider = provider_for_config(cfg)
            if provider == 'deepseek' and (
                type(cfg.get('ssl_verify')) is not bool or cfg.get('ssl_verify') is not True
            ):
                raise ValueError('DeepSeek requires TLS certificate verification to be enabled.')
            self._ai_probe_persist_enabled = self.ai_enabled.isChecked()
            cfg['enabled'] = True
            cfg['base_url'] = canonical_base_url(cfg.get('base_url') or '', provider=provider)
            if not cfg.get('model'):
                from tools.intranet_llm import INTRANET_DEFAULT_MODEL
                cfg['model'] = DEEPSEEK_DEFAULT_MODEL if provider == 'deepseek' else INTRANET_DEFAULT_MODEL
                self.ai_model.setText(cfg['model'])
            self.ai_base_url.setText(cfg['base_url'])
            if provider == 'intranet':
                self.ai_enabled.setChecked(True)
        except Exception as exc:
            self.ai_status.setText(str(exc))
            show_error(self, '模型服务' if zh else 'Model service', str(exc))
            return
        self.ai_probe_btn.setEnabled(False)
        self.ai_status.setText('正在探测…' if zh else 'Probing…')
        self._save_loading.start_busy('正在探测模型服务…' if zh else 'Probing model service…')
        self._ai_probe_worker = _AiProbeWorker(cfg, self)
        self._ai_probe_worker.completed.connect(self._on_ai_probe_ok)
        self._ai_probe_worker.failed.connect(self._on_ai_probe_fail)
        self._ai_probe_worker.finished.connect(lambda: self.ai_probe_btn.setEnabled(True))
        self._ai_probe_worker.start()

    def _apply_detected_native_tools(self):
        idx = self.ai_agent_capability.findData('native_tools')
        if idx >= 0:
            self.ai_agent_capability.setCurrentIndex(idx)
        self.ai_enable_native_tools_btn.hide()
        self._save_intranet_model()

    def _on_ai_probe_ok(self, payload):
        zh = self.language == 'zh'
        if isinstance(payload, dict):
            models = payload.get('models') or []
            tool_probe = payload.get('tool_probe')
        else:
            models = payload or []
            tool_probe = None
        names = [str(item) for item in models if str(item).strip()]
        self._save_loading.finish('模型连通正常' if zh else 'Model reachable')
        current = self.ai_model.text().strip()
        self._ai_available_models = names
        if not current and names:
            self.ai_model.setText(names[0])
        self._schedule_ai_provider_control_fit()
        current_cap = str(self.ai_agent_capability.currentData() or 'unknown')
        tool_hint = ''
        show_enable_btn = False
        if isinstance(tool_probe, dict):
            if tool_probe.get('supported'):
                if current_cap == 'unknown':
                    tool_hint = (
                        '；检测到支持原生工具调用（当前为未声明，可点击右侧按钮启用）'
                        if zh else
                        '; native tools supported (currently undeclared — click button to enable)'
                    )
                    show_enable_btn = True
                elif current_cap == 'native_tools':
                    tool_hint = '；原生工具调用校验通过' if zh else '; native tools verified'
            else:
                if current_cap == 'native_tools':
                    tool_hint = (
                        '；原生工具探测未通过，运行时将自动回退文本协议'
                        if zh else
                        '; native tools probe failed; runtime will fall back to text protocol'
                    )
        self.ai_enable_native_tools_btn.setVisible(show_enable_btn)
        if names:
            probe_msg = (f'可用，共 {len(names)} 个模型' if zh else f'Ready, {len(names)} model(s)') + tool_hint
            self.ai_status.setText(probe_msg)
            try:
                from tools.intranet_llm import upsert_model_item
                # /models only supplies model names.  It must never infer or
                # elevate the separately declared Agent capability.
                cfg = self._ai_cfg_from_ui()
                provider = cfg.get('provider', 'intranet')
                cfg['enabled'] = (
                    True if provider == 'intranet'
                    else bool(self._ai_probe_persist_enabled)
                )
                cfg['available_models'] = names
                if not cfg.get('model') and names:
                    cfg['model'] = names[0]
                    self.ai_model.setText(names[0])
                saved = upsert_model_item(cfg, token_action=self._ai_token_action())
                self._ai_editing_id = saved.get('id')
                self._ai_original_provider = saved.get('provider', 'intranet')
                self._refresh_ai_list()
                # BUG-023: _refresh_ai_list 会重填表单并把状态改回「已保存」，需恢复本次探测成功结果
                self.ai_status.setText(probe_msg)
                self.ai_enable_native_tools_btn.setVisible(show_enable_btn)
            except Exception as exc:
                self.ai_status.setText(str(exc))
        else:
            self.ai_status.setText(
                ('已连通，但 /v1/models 列表为空，请手填模型名' if zh else
                 'Reachable, but /v1/models is empty. Type the model name.') + tool_hint
            )

    def _on_ai_probe_fail(self, message):
        self._save_loading.fail('探测失败' if self.language == 'zh' else 'Probe failed')
        self.ai_status.setText(str(message or ''))
        from ui.confirm_dialog import show_error
        show_error(self, '模型服务' if self.language == 'zh' else 'Model service', str(message or ''))

    def _current_reminder_time_text(self) -> str:
        from tools.daily_reports import DEFAULT_REMINDER
        if getattr(self, '_reminder_uses_timeedit', False):
            return self.reminder_time.time().toString('HH:mm')
        # SpinBox 仅小时时补 :00
        try:
            hour = int(self.reminder_time.value())
        except Exception:
            hour = int(str(DEFAULT_REMINDER.get('time') or '17:30').split(':', 1)[0])
        return f'{max(0, min(23, hour)):02d}:00'

    def _current_noon_time_text(self) -> str:
        if getattr(self, '_reminder_uses_timeedit', False):
            return self.reminder_noon_time.time().toString('HH:mm')
        try:
            hour = int(self.reminder_noon_time.value())
        except Exception:
            hour = 12
        return f'{max(0, min(23, hour)):02d}:00'

    def _current_briefing_time_text(self) -> str:
        if getattr(self, '_reminder_uses_timeedit', False):
            return self.briefing_time.time().toString('HH:mm')
        try:
            hour = int(self.briefing_time.value())
        except Exception:
            hour = 9
        return f'{max(0, min(23, hour)):02d}:00'

    def _load_briefing_controls(self) -> None:
        from PyQt6.QtCore import QTime
        from tools.morning_briefing import list_intranet_briefing_models, load_briefing_settings
        b_cfg = load_briefing_settings()
        self.briefing_enabled.blockSignals(True)
        self.briefing_enabled.setChecked(bool(b_cfg.get('enabled', True)))
        self.briefing_enabled.blockSignals(False)
        b_time = str(b_cfg.get('time') or '09:00')
        if getattr(self, '_reminder_uses_timeedit', False):
            parsed_b = QTime.fromString(b_time, 'HH:mm')
            if not parsed_b.isValid():
                parsed_b = QTime(9, 0)
            self.briefing_time.blockSignals(True)
            self.briefing_time.setTime(parsed_b)
            self.briefing_time.blockSignals(False)
        else:
            try:
                b_hour = int(b_time.split(':', 1)[0])
            except (TypeError, ValueError, IndexError):
                b_hour = 9
            self.briefing_time.blockSignals(True)
            self.briefing_time.setValue(max(0, min(23, b_hour)))
            self.briefing_time.blockSignals(False)
        self.briefing_weekdays.blockSignals(True)
        self.briefing_weekdays.setChecked(bool(b_cfg.get('weekdays_only', True)))
        self.briefing_weekdays.blockSignals(False)
        self.briefing_ai_enabled.blockSignals(True)
        self.briefing_ai_enabled.setChecked(bool(b_cfg.get('ai_enabled', True)))
        self.briefing_ai_enabled.blockSignals(False)

        wanted_mid = str(b_cfg.get('model_id') or '')
        self._refresh_briefing_model_combo(wanted_mid=wanted_mid)

    def _refresh_briefing_model_combo(self, *, wanted_mid: str | None = None) -> None:
        if not hasattr(self, 'briefing_model') or self.briefing_model is None:
            return
        from tools.morning_briefing import format_model_label, list_intranet_briefing_models, load_briefing_settings
        if wanted_mid is None:
            cur_data = self.briefing_model.currentData()
            wanted_mid = str(cur_data) if cur_data is not None else str(load_briefing_settings().get('model_id') or '')
        self.briefing_model.blockSignals(True)
        self.briefing_model.clear()
        zh = self.language == 'zh'
        self.briefing_model.addItem('自动（当前启用内网模型）' if zh else 'Auto (active intranet model)', '')
        for m in list_intranet_briefing_models():
            mid = str(m.get('id') or '')
            label = format_model_label(m.get('name'), m.get('model'))
            self.briefing_model.addItem(label, mid)
        idx = self.briefing_model.findData(wanted_mid)
        self.briefing_model.setCurrentIndex(idx if idx >= 0 else 0)
        self.briefing_model.blockSignals(False)

    def _preview_morning_briefing(self) -> None:
        win = self.window()
        opener = getattr(win, 'open_morning_briefing_dialog', None)
        if callable(opener):
            opener()
            return
        from ui.morning_briefing_popup import MorningBriefingDialog
        dlg = MorningBriefingDialog(self, on_settings_saved=lambda _s: self._load_briefing_controls())
        dlg.exec()

    def _current_quick_jot_hotkey_value(self) -> str:
        from tools.daily_reports import normalize_hotkey_spec
        idx = self.quick_jot_hotkey.currentIndex()
        raw_text = self.quick_jot_hotkey.currentText().strip()
        if idx >= 0 and self.quick_jot_hotkey.itemText(idx) == raw_text:
            data = self.quick_jot_hotkey.itemData(idx)
            return '' if data == '' else normalize_hotkey_spec(data)
        return normalize_hotkey_spec(raw_text)

    def _persist_reminder_settings(
        self,
        *,
        notify_ui: bool = True,
        show_toast: bool = True,
        draft: dict | None = None,
    ):
        """写入日报提醒并通知日报页；返回规范化后的设置。"""
        from tools.daily_reports import load_reminder_settings, save_reminder_settings
        current = load_reminder_settings()
        draft = draft if isinstance(draft, dict) else {}
        time_text = str(draft.get('time') or self._current_reminder_time_text())
        noon_enabled = (
            bool(draft['noon_enabled']) if 'noon_enabled' in draft
            else self.reminder_noon_enabled.isChecked()
        )
        noon_time = str(draft.get('noon_time') or self._current_noon_time_text())
        hotkey_spec = (
            str(draft['quick_jot_hotkey']) if 'quick_jot_hotkey' in draft
            else self._current_quick_jot_hotkey_value()
        )
        with_ts = (
            bool(draft['quick_jot_timestamp']) if 'quick_jot_timestamp' in draft
            else self.quick_jot_timestamp.isChecked()
        )
        previous_time = current.get('time')
        previous_enabled = bool(current.get('enabled'))
        previous_noon_time = current.get('noon_time')
        previous_noon_enabled = bool(current.get('noon_enabled'))
        current['enabled'] = (
            bool(draft['enabled']) if 'enabled' in draft
            else self.reminder_enabled.isChecked()
        )
        current['time'] = time_text
        current['noon_enabled'] = noon_enabled
        current['noon_time'] = noon_time
        current['quick_jot_hotkey'] = hotkey_spec
        current['quick_jot_timestamp'] = with_ts
        # 改时间或重新开启时允许当天再提醒一次
        if previous_time != time_text or (not previous_enabled and current['enabled']):
            current['last_reminder_date'] = ''
            current['snooze_until'] = ''
        if previous_noon_time != noon_time or (not previous_noon_enabled and noon_enabled):
            current['last_noon_reminder_date'] = ''
            current['snooze_until'] = ''
        normalized = save_reminder_settings(current)

        # 同步保存早晨项目进度 AI 提醒配置
        try:
            from tools.morning_briefing import load_briefing_settings, save_briefing_settings
            b_cur = load_briefing_settings()
            prev_b_time = b_cur.get('time')
            prev_b_on = bool(b_cur.get('enabled', True))
            b_cur['enabled'] = (
                bool(draft['briefing_enabled']) if 'briefing_enabled' in draft
                else self.briefing_enabled.isChecked()
            )
            b_cur['time'] = str(draft.get('briefing_time') or self._current_briefing_time_text())
            b_cur['weekdays_only'] = (
                bool(draft['briefing_weekdays']) if 'briefing_weekdays' in draft
                else self.briefing_weekdays.isChecked()
            )
            b_cur['ai_enabled'] = (
                bool(draft['briefing_ai_enabled']) if 'briefing_ai_enabled' in draft
                else self.briefing_ai_enabled.isChecked()
            )
            b_cur['model_id'] = (
                str(draft['briefing_model_id']) if 'briefing_model_id' in draft
                else str(self.briefing_model.currentData() or '')
            )
            if prev_b_time != b_cur['time'] or (not prev_b_on and b_cur['enabled']):
                b_cur['last_shown_date'] = ''
                b_cur['muted_date'] = ''
                b_cur['snooze_until'] = ''
            save_briefing_settings(b_cur)
            win = self.window()
            if win is not None and hasattr(win, '_push_dashboard_summary'):
                win._push_dashboard_summary()
            if win is not None and hasattr(win, '_check_daily_reminder_tick'):
                win._check_daily_reminder_tick()
        except Exception:
            pass

        if notify_ui:
            self.reminder_settings_changed.emit(normalized)
        if show_toast:
            from ui.confirm_dialog import show_success
            show_success(
                self,
                '日报提醒' if self.language == 'zh' else 'Daily reminder',
                '提醒设置已保存，已与日报页同步。' if self.language == 'zh' else
                'Reminder saved and synced with Daily Report.',
            )
        return normalized

    def _set_inline_save_status(self, text: str, *, tone: str = 'muted'):
        badge = getattr(self, 'save_status_badge', None)
        if badge is None:
            return
        if tone == 'ok':
            from datetime import datetime
            stamp = datetime.now().strftime('%H:%M:%S')
            badge.setText(f'✓ {text}（{stamp}）')
            badge.setStyleSheet('color: #247F75; font-weight: 600;')
        elif tone == 'busy':
            badge.setText(f'⏳ {text}')
            badge.setStyleSheet('color: #6C58D9; font-weight: 600;')
        elif tone == 'err':
            badge.setText(f'✕ {text}')
            badge.setStyleSheet('color: #C45371; font-weight: 600;')
        else:
            badge.setText(text)
            badge.setStyleSheet('')

    def _flash_button_saved(self, button: QPushButton, restore_cb):
        self._save_badge_gen += 1
        gen = self._save_badge_gen
        zh = self.language == 'zh'
        button.setText('✓ 已保存' if zh else '✓ Saved')

        def _revert():
            if gen != self._save_badge_gen:
                return
            restore_cb()

        QTimer.singleShot(1600, _revert)

    def _save_reminder_settings(self):
        if self._settings_save_in_progress or self._ai_save_in_progress or self._reminder_save_in_progress:
            return
        zh = self.language == 'zh'
        self._reminder_save_in_progress = True
        self._disable_save_actions()
        self.reminder_save_btn.setText('保存中…' if zh else 'Saving…')
        self._set_inline_save_status('正在保存提醒与热键…' if zh else 'Saving reminder & hotkey…', tone='busy')
        self._save_loading.start_busy('正在保存提醒与热键…' if zh else 'Saving reminder & hotkey…', immediate=True)
        self._save_loading.repaint()
        QTimer.singleShot(40, self._commit_reminder_save)

    def _commit_reminder_save(self):
        zh = self.language == 'zh'
        if not self._reminder_save_in_progress:
            return
        try:
            self._persist_reminder_settings(notify_ui=True, show_toast=False)
            self._reminder_save_in_progress = False
            self._restore_save_actions()
            self._save_loading.finish('提醒与热键已保存' if zh else 'Reminder saved')
            self._set_inline_save_status(
                '提醒与热键已保存并同步' if zh else 'Reminder & hotkey saved',
                tone='ok',
            )
            self._flash_button_saved(
                self.reminder_save_btn,
                lambda: self.reminder_save_btn.setText('保存提醒与热键' if self.language == 'zh' else 'Save reminder & hotkey'),
            )
        except Exception as exc:
            self._reminder_save_in_progress = False
            self._restore_save_actions()
            self.reminder_save_btn.setText('保存提醒与热键' if zh else 'Save reminder & hotkey')
            self._save_loading.fail(str(exc))
            self._set_inline_save_status(str(exc), tone='err')
            from ui.confirm_dialog import show_warning
            show_warning(self, '日报提醒' if zh else 'Daily reminder', str(exc))

    def showEvent(self, event):
        super().showEvent(event)
        # 从日报改过文件、或其它入口改过时，进入设置页立刻对齐
        self._load_reminder_values()

    def _refresh_shortcuts_summary(self):
        from ui.navigation_model import display_name
        zh = self.language == 'zh'
        names = [display_name(i, self.language) for i in getattr(self, '_floating_shortcuts', [])]
        if not names:
            self.shortcuts_summary.setText('' if zh else '')
            return
        joined = ' · '.join(names)
        self.shortcuts_summary.setText(
            f'当前快捷：{joined}' if zh else f'Shortcuts: {joined}'
        )

    def _refresh_close_behavior_hint(self, *_args):
        zh = self.language == 'zh'
        ask = self.close_ask.isChecked()
        action = self.close_default_action.currentData()
        action_text = (
            ('隐藏到系统托盘' if zh else 'hide to tray')
            if action == 'minimize' else
            ('退出软件' if zh else 'exit the app')
        )
        if ask:
            self.close_behavior_hint.setText(
                '关闭时会弹出选择：隐藏到托盘或退出；可勾选“关闭时不再提示”。' if zh else
                'Closing will ask: tray or exit; you can choose not to ask again.'
            )
            self.safety_note.hide()
        else:
            self.close_behavior_hint.setText(
                f'关闭时不再提示，直接「{action_text}」；勾选“恢复关闭提示”可重新弹出选择。' if zh else
                f'Close will immediately {action_text}; enable Restore close prompt to ask again.'
            )
            # 安全提醒仅对「直接退出」显示
            if action == 'exit':
                self.safety_note.setText(
                    '直接退出会关闭主窗口、悬浮栏与托盘。' if zh else
                    'Exit closes the main window, floating bar and tray.'
                )
                self.safety_note.show()
            else:
                self.safety_note.hide()

    def _set_settings_save_result(self, success: bool, message: str = ''):
        """Receive the production apply result from MainWindow._apply_settings."""
        if not self._settings_save_in_progress:
            return
        self._settings_save_result = bool(success)
        self._settings_save_in_progress = False
        self._restore_save_actions()
        self._save_feedback_source = None
        zh = self.language == 'zh'
        if success:
            self._save_loading.finish('设置已保存' if zh else 'Settings saved')
            self._set_inline_save_status('设置已应用并保存' if zh else 'Settings applied and saved', tone='ok')
            self._flash_button_saved(self.save_btn, self._refresh_general_save_scope_text)
        else:
            err_msg = message or ('设置保存失败' if zh else 'Settings save failed')
            self._save_loading.fail(err_msg)
            self._set_inline_save_status(err_msg, tone='err')
            self._refresh_general_save_scope_text()

    def _save(self):
        """Commit general preferences and the current reminder draft as one user action."""
        if self._settings_save_in_progress or self._ai_save_in_progress or self._reminder_save_in_progress:
            return
        zh = self.language == 'zh'
        self._settings_save_result = None
        self._settings_save_in_progress = True
        self._save_feedback_source = 'settings'
        self._pending_settings_save_values = deepcopy(self.values())
        self._pending_reminder_save = {
            'enabled': self.reminder_enabled.isChecked(),
            'time': self._current_reminder_time_text(),
            'noon_enabled': self.reminder_noon_enabled.isChecked(),
            'noon_time': self._current_noon_time_text(),
            'quick_jot_hotkey': self._current_quick_jot_hotkey_value(),
            'quick_jot_timestamp': self.quick_jot_timestamp.isChecked(),
            'briefing_enabled': self.briefing_enabled.isChecked(),
            'briefing_time': self._current_briefing_time_text(),
            'briefing_weekdays': self.briefing_weekdays.isChecked(),
            'briefing_ai_enabled': self.briefing_ai_enabled.isChecked(),
            'briefing_model_id': str(self.briefing_model.currentData() or ''),
        }
        self._disable_save_actions()
        self.save_btn.setText('保存中…' if zh else 'Saving…')
        self._set_inline_save_status('正在保存并应用设置…' if zh else 'Saving and applying settings…', tone='busy')
        self._save_loading.start_busy(
            '正在保存设置…' if zh else 'Saving settings…',
            immediate=True,
        )
        self._save_loading.repaint()
        # 给动画浮层留出真实首帧绘制窗口，再执行本地落盘与主窗口应用
        QTimer.singleShot(40, self._commit_settings_save)

    def _commit_settings_save(self):
        zh = self.language == 'zh'
        if not self._settings_save_in_progress:
            return
        # Persist the reminder draft before the main-window callback. The
        # callback intentionally reloads only general settings, so this value
        # cannot be replaced by an older on-disk snapshot during the same click.
        try:
            pending_reminder = dict(self._pending_reminder_save or {})
            pending_settings = dict(self._pending_settings_save_values or self.values())
            self._persist_reminder_settings(
                notify_ui=True,
                show_toast=False,
                draft=pending_reminder,
            )
            self.settings_changed.emit(pending_settings)
        except Exception as exc:
            self._set_settings_save_result(False, str(exc))
        else:
            # A panel can be used without MainWindow in isolated tests/previews.
            # In production MainWindow reports success or failure synchronously.
            if self._settings_save_result is None:
                self._set_settings_save_result(
                    False,
                    '未收到主窗口保存回执' if zh else 'No main-window save receipt',
                )
        finally:
            self._pending_settings_save_values = None
            self._pending_reminder_save = None

    def _restore_defaults(self):
        from ui.confirm_dialog import confirm_action
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '恢复默认设置' if zh else 'Restore default settings',
            (
                '确定将常规偏好（外观、字体、启动项、快捷键、悬浮栏快捷入口等）恢复为默认值吗？\n'
                '（不会删除您的数据库/服务器配置、AI 模型配置或需求/学习数据）'
            ) if zh else (
                'Restore general preferences (appearance, font, startup, shortcuts, quick panel) to defaults?\n'
                '(Your connections, servers, AI models, and personal data will NOT be deleted.)'
            ),
            confirm_text='恢复默认' if zh else 'Restore',
            cancel_text='取消' if zh else 'Cancel',
            danger=True,
        ):
            return
        self.load_values(DEFAULT_SETTINGS, reload_external=False)
        self._save()

    def _reset_layout_prefs(self):
        """复位已知分栏偏好；不删业务数据/主题/字体。"""
        from config import save_requirement_ui
        save_requirement_ui({
            'splitter_sizes': [320, 780],
            'content_splitter_sizes': [160, 640],
        })
        try:
            from tools.interface_debug_store import DEFAULT_UI_PREFS, update_ui_prefs
            update_ui_prefs({
                'splitter_sizes': {
                    mode: list(sizes)
                    for mode, sizes in DEFAULT_UI_PREFS['splitter_sizes'].items()
                },
                'request_test_splitter_sizes': list(
                    DEFAULT_UI_PREFS['request_test_splitter_sizes']
                ),
            })
        except Exception:
            pass
        self.layout_prefs_reset.emit()
        from ui.confirm_dialog import show_info
        zh = self.language == 'zh'
        show_info(
            self,
            '布局已复位' if zh else 'Layout reset',
            '已恢复需求管理与接口排查的分栏默认尺寸；其它数据未改动。'
            if zh else
            'Requirement and interface-debug splitter sizes were restored. Other data is unchanged.',
        )

    def eventFilter(self, watched, event):
        if watched is self.title and event.type() == QEvent.Type.MouseButtonRelease:
            self._secret_clicks += 1
            if self._secret_clicks >= 5:
                self._secret_clicks = 0
                self._unlock_keep_awake()
        return super().eventFilter(watched, event)

    def _unlock_keep_awake(self):
        if self._secret_unlocked:
            return
        key, accepted = QInputDialog.getText(
            self,
            '验证' if self.language == 'zh' else 'Verification',
            '输入密钥' if self.language == 'zh' else 'Enter key',
            QLineEdit.EchoMode.Password,
        )
        if not accepted:
            return
        if key != 'Lihp':
            from ui.confirm_dialog import show_warning
            show_warning(
                self,
                '验证失败' if self.language == 'zh' else 'Verification failed',
                '密钥不正确。' if self.language == 'zh' else 'Incorrect key.',
            )
            return
        self._secret_unlocked = True
        self.keep_awake_group.show()

    def set_language(self, language):
        self.language = language
        self._translate_section_navigation()
        zh = language == 'zh'
        self.title.setText('设置' if zh else 'Settings')
        self.subtitle.setText('外观与本机偏好' if zh else 'Appearance and local preferences')
        self.appearance_group.setTitle('外观' if zh else 'Appearance')
        self.theme_hint.setText(
            '选择界面外观；布局与数据不变。' if zh else
            'Choose appearance; layout and data stay the same.'
        )
        self.theme_hint.hide()
        self.appearance_group.setToolTip(
            '主题仅改变外观，不影响文件、数据、SVN 与功能位置。' if zh else
            'Themes only change appearance — never files, data, SVN or feature placement.'
        )
        self._refresh_theme_cards()
        if hasattr(self, 'theme_label'):
            self.theme_label.setText('外观主题' if zh else 'Theme')
            self.theme_display.setText('晴空棱镜 (Sky Prism)' if zh else 'Sky Prism')
        self.brand_title.setText('晴空棱镜 / Prism' if zh else 'Sky Prism')
        self.brand_description.setText('淡紫磨砂 · 冰白工作区 · 清晰的信息层级' if zh else 'Soft lilac glass · Ice-white surfaces · Clear hierarchy')
        self.font_label.setText('全局字体大小' if zh else 'Global font size')
        self.density_label.setText('信息密度' if zh else 'Information density')
        self.density_combo.setItemText(0, '紧凑' if zh else 'Compact')
        self.density_combo.setItemText(1, '舒适' if zh else 'Comfortable')
        self.sidebar_collapsed_label.setText('导航栏' if zh else 'Navigation')
        self.sidebar_collapsed_check.setText(
            '启动时收起侧栏' if zh else 'Collapse sidebar on startup'
        )
        self.default_language_label.setText('默认界面语言' if zh else 'Default language')
        self.home_username_label.setText('首页称呼' if zh else 'Home greeting name')
        self.home_username_edit.setPlaceholderText('首页问候里显示的名字' if zh else 'Name shown in the home greeting')
        self.reset_layout_label.setText('分栏布局' if zh else 'Splitter layout')
        self.reset_layout_btn.setText('复位界面布局' if zh else 'Reset layout')
        self.reset_layout_btn.setToolTip(
            '恢复需求管理、接口排查等页面分栏默认尺寸，不删除业务数据。'
            if zh else
            'Restore default splitter sizes for Requirements and Interface Debug. Does not delete data.'
        )
        self.float_group.setTitle('悬浮工具栏' if zh else 'Floating toolbar')
        self.opacity_label.setText('透明度' if zh else 'Opacity')
        self.always_on_top_label.setText('保持在其他窗口上方' if zh else 'Always on top')
        self.always_on_top.setText('启用' if zh else 'Enabled')
        self.show_on_startup_label.setText('启动软件时显示' if zh else 'Show on startup')
        self.show_on_startup.setText('启用' if zh else 'Enabled')
        self.shortcuts_group.setTitle('快捷入口' if zh else 'Shortcuts')
        self.edit_shortcuts_label.setText('编辑' if zh else 'Edit')
        self.edit_shortcuts_btn.setText('编辑快捷入口' if zh else 'Edit shortcuts')
        self._refresh_shortcuts_summary()
        self.reset_position_label.setText('位置异常时' if zh else 'If position is lost')
        self.reset_position_btn.setText('重置到屏幕右侧' if zh else 'Reset to screen right')
        self.reminder_group.setTitle('日报、随手记与早晨项目提醒' if zh else 'Daily & Morning Project Reminders')
        self.reminder_enabled_label.setText('每日到点提醒' if zh else 'Daily reminder')
        self.reminder_enabled.setText('启用（到点轻弹随手记卡片）' if zh else 'Enabled (gentle Quick Jot prompt)')
        self.reminder_time_label.setText('下班提醒时间' if zh else 'Evening time')
        self.reminder_noon_label.setText('午间小结提醒' if zh else 'Midday check-in')
        self.reminder_noon_enabled.setText('启用' if zh else 'Enable')
        self.quick_jot_hotkey_label.setText('随手记全局热键' if zh else 'Quick Jot hotkey')
        self.quick_jot_timestamp_label.setText('随手记时间前缀' if zh else 'Timestamp prefix')
        self.quick_jot_timestamp.setText('默认附带 [HH:mm]' if zh else 'Prepend [HH:mm] by default')
        self.briefing_label.setText('早晨项目进度提醒' if zh else 'Morning project briefing')
        self.briefing_enabled.setText('启用' if zh else 'Enable')
        self.briefing_weekdays.setText('仅工作日' if zh else 'Weekdays only')
        self.briefing_ai_label.setText('晨报内网 AI 分析' if zh else 'Morning AI analysis')
        self.briefing_ai_enabled.setText('启用 AI 点评' if zh else 'Enable AI insights')
        self.briefing_preview_btn.setText('立即查看晨报' if zh else 'Open briefing now')
        if self.briefing_model.count() > 0:
            self.briefing_model.setItemText(0, '自动（当前启用内网模型）' if zh else 'Auto (active intranet model)')
        self.reminder_save_btn.setText('保存提醒与热键' if zh else 'Save reminder & hotkey')
        if hasattr(self, 'reminder_save_hint'):
            self.reminder_save_hint.setText(
                '也可直接点右下角「应用并保存偏好」统一保存'
                if zh else
                'Or click Apply preferences below to save all together'
            )
        self.behavior_group.setTitle('关闭与交互' if zh else 'Close & interaction')
        self.close_ask_label.setText('关闭提示' if zh else 'Close prompt')
        self.close_ask.setText('恢复关闭提示' if zh else 'Restore close prompt')
        self.close_default_label.setText('关闭时不再提示 · 默认操作' if zh else 'Default when not asking')
        self.close_default_action.setItemText(0, '隐藏到系统托盘' if zh else 'Hide to system tray')
        self.close_default_action.setItemText(1, '退出软件' if zh else 'Exit application')
        self.copy_duration_label.setText('“已复制”提示时长' if zh else '“Copied” toast duration')
        self._refresh_close_behavior_hint()
        self.keep_awake_group.setTitle('远程会话守护' if zh else 'Remote session guard')
        self.keep_awake_enabled_label.setText('防止自动锁屏' if zh else 'Prevent automatic lock')
        self.keep_awake_enabled.setText('启用' if zh else 'Enabled')
        self.keep_awake_interval_label.setText('活动间隔' if zh else 'Activity interval')
        self.keep_awake_interval.setSuffix(' 分钟' if zh else ' min')
        self.keep_awake_note.setText(
            '启用后按设定间隔发送极小鼠标活动并立即复位，仅在 PengTools 运行期间生效。'
            if zh else
            'Sends tiny mouse activity at the selected interval and immediately restores it; active only while PengTools runs.'
        )
        self.security_group.setTitle('安全与安测' if zh else 'Security')
        self.security_ssl_verify_label.setText('HTTPS 校验证书' if zh else 'Verify HTTPS certs')
        self.intranet_open_label.setText('内网模式（放开产品限制）' if zh else 'Intranet mode (relax product limits)')
        self.intranet_open.setText('启用（重启生效）' if zh else 'Enabled (restart to apply)')
        self.diag_export_btn.setText('导出诊断包…' if zh else 'Export diagnostics…')
        self.conn_transfer_label.setText('连接备份与迁移' if zh else 'Connection transfer')
        self.conn_export_btn.setText('导出全部连接…' if zh else 'Export connections…')
        self.conn_export_btn.setToolTip(
            '统一导出模型、数据中心数据库与 SSH 服务器连接；默认脱敏，可选口令加密迁移包'
            if zh else
            'Export model, database, and SSH server connections (sanitized by default or passphrase-encrypted)'
        )
        self.conn_import_btn.setText('导入连接…' if zh else 'Import connections…')
        self.conn_import_btn.setToolTip(
            '导入 PengTools 连接包（含脱敏与加密迁移包）或 Claude Code 配置文件'
            if zh else
            'Import a PengTools connection bundle (sanitized or encrypted) or Claude Code JSON config'
        )
        self.security_ssl_verify.setText('启用（推荐）' if zh else 'Enabled (recommended)')
        self.security_confirm_remote_label.setText('远程请求确认' if zh else 'Confirm remote requests')
        self.security_confirm_remote.setText('启用（推荐）' if zh else 'Enabled (recommended)')
        self.security_note.setText(
            '默认校验证书并对非本机目标二次确认。内网自签可在请求测试页临时关闭校验。'
            'SSH 密码使用 Windows DPAPI 加密存本机 data/。'
            if zh else
            'TLS verification and remote-target confirmation are on by default. '
            'You may disable TLS check temporarily for self-signed hosts. '
            'SSH passwords use Windows DPAPI in local data/.'
        )
        self.oracle_group.setTitle('Oracle 兼容' if zh else 'Oracle compatibility')
        self.oracle_mode_label.setText('客户端模式' if zh else 'Client mode')
        self.oracle_mode.setItemText(0, '自动（优先 Thin）' if zh else 'Auto (Thin first)')
        self.oracle_home_label.setText('Oracle 主目录' if zh else 'Oracle home')
        self.oracle_home_browse.setText('浏览' if zh else 'Browse')
        self.oracle_oci_label.setText('OCI 库（oci.dll）' if zh else 'OCI library (oci.dll)')
        self.oracle_oci_browse.setText('选择文件' if zh else 'Choose file')
        self.oracle_diag_btn.setText('诊断' if zh else 'Diagnose')
        self.oceanbase_group.setTitle('OceanBase' if zh else 'OceanBase')
        self.oceanbase_driver_label.setText('ODBC 驱动' if zh else 'ODBC driver')
        self.oceanbase_agent_jar_label.setText('Java Agent JAR' if zh else 'Java Agent JAR')
        self.oceanbase_agent_jar_browse.setText('导入' if zh else 'Import')
        self.oceanbase_java_label.setText('Java 21' if zh else 'Java 21')
        self.oceanbase_java_browse.setText('选择' if zh else 'Choose')
        self.oceanbase_refresh_btn.setText('刷新' if zh else 'Refresh')
        auto = '自动（OceanBase ODBC 2.0 Driver）' if zh else 'Auto (OceanBase ODBC 2.0 Driver)'
        if self.oceanbase_driver.count():
            self.oceanbase_driver.setItemText(0, auto)
        self.oceanbase_note.setText(
            'Oracle 模式使用已安装的 OceanBase ODBC 2.0 Driver。请安装 64 位 MSI，不要把安装包路径填进驱动名。'
            'MySQL 模式使用内置 pymysql，不需要这个驱动。'
            if zh else
            'Oracle mode uses the installed OceanBase ODBC 2.0 Driver. Install the 64-bit MSI; do not enter the installer path as the driver name. '
            'MySQL mode uses the built-in pymysql driver and does not need it.'
        )
        self._refresh_oceanbase_status()
        self.oracle_note.setText(
            '所有 Oracle 连接共用。Thick 必须指向完整的 64 位 Instant Client 19（含 oci.dll 和 oraociei19.dll）。'
            '路径含中文（如「AI辅助编程」）时 OCI 会加载失败并误报 DPI-1072，请整夹拷到 C:\\oracle\\instantclient_19_24。'
            '不要用 PL/SQL 的 11g/32 位库。改完请重启。'
            if zh else
            'Shared by all Oracle connections. Thick needs 64-bit Instant Client 19 oci.dll, not the 11g/32-bit client used by PL/SQL Developer. Restart after changes.'
        )
        self.ai_token_row.set_language(self.language)
        self._refresh_oracle_status()
        self.restore_btn.setText('恢复默认设置' if zh else 'Restore defaults')
        self._refresh_general_save_scope_text()
        self.save_btn.setToolTip(
            '保存一般偏好与日报提醒；模型和响应设置请使用模型服务区的独立按钮。'
            if zh else
            'Saves general preferences and the daily reminder; use the model-service button for model and response settings.'
        )
        self.ai_group.setTitle('模型服务' if zh else 'Model service')
        self.ai_name_label.setText('配置名称' if zh else 'Config name')
        self.ai_provider_label.setText('服务商' if zh else 'Provider')
        self.ai_protocol.setItemText(self.ai_protocol.findData('openai'), 'OpenAI 兼容' if zh else 'OpenAI-compatible')
        self.ai_protocol.setItemText(self.ai_protocol.findData('anthropic'), 'Anthropic · Claude Code')
        self.ai_protocol.setToolTip(
            '接口协议：OpenAI = /v1/chat/completions；Anthropic = /v1/messages（内网 Claude Code 网关）'
            if zh else
            'API protocol: OpenAI = /v1/chat/completions; Anthropic = /v1/messages (Claude Code gateway)'
        )
        provider = self.ai_provider.currentData()
        self.ai_provider.setItemText(
            self.ai_provider.findData('intranet'),
            '内网兼容服务' if zh else 'Intranet-compatible service',
        )
        deepseek_index = self.ai_provider.findData('deepseek')
        if deepseek_index >= 0:
            self.ai_provider.setItemText(deepseek_index, 'DeepSeek')
        unsupported_index = self.ai_provider.findData(provider)
        if provider not in ('intranet', 'deepseek') and unsupported_index >= 0:
            self.ai_provider.setItemText(
                unsupported_index,
                f'不支持的服务商：{provider}' if zh else f'Unsupported provider: {provider}',
            )
        self.ai_new_btn.setText('新建' if zh else 'New')
        self.ai_copy_btn.setText('复制' if zh else 'Copy')
        self.ai_del_btn.setText('删除' if zh else 'Delete')
        self.ai_default_btn.setText('设为默认' if zh else 'Set default')
        self.ai_import_btn.setText('从 Claude Code 导入' if zh else 'Import from Claude Code')
        self.ai_import_btn.setToolTip(
            '读取本机 VS Code Claude Code 插件或 ~/.claude/settings.json 的 ANTHROPIC_* 配置；'
            'Token 加密后只保存在本机' if zh else
            'Reads ANTHROPIC_* settings from the local VS Code Claude Code extension or ~/.claude/settings.json; '
            'the token is encrypted and kept on this computer only'
        )
        self.ai_transfer_btn.setText('导入 / 导出' if zh else 'Import / Export')
        self.ai_transfer_btn.setToolTip(
            '导出模型连接包（默认脱敏，可选口令加密）或导入已有连接包'
            if zh else
            'Export model connections (sanitized or passphrase-encrypted) or import a bundle'
        )
        self.ai_export_conn_action.setText('导出模型连接…' if zh else 'Export model connections…')
        self.ai_import_conn_action.setText('导入模型连接…' if zh else 'Import model connections…')
        self.ai_enabled_label.setText('启用' if zh else 'Enable')
        self.ai_enabled.setText('允许访问已配置的内网 Base URL' if zh else 'Allow the configured intranet URL')
        capability_labels = (
            ('未声明（安全默认）', 'Undeclared (safe default)'),
            ('原生工具调用', 'Native tool calls'),
            ('严格 JSON 协议', 'Strict JSON protocol'),
            ('仅文本 / 草稿', 'Text only / draft'),
        )
        for index, (zh_text, en_text) in enumerate(capability_labels):
            self.ai_agent_capability.setItemText(index, zh_text if zh else en_text)
        self.ai_agent_capability_label.setText('Agent 能力声明' if zh else 'Agent capability')
        self.ai_context_window_label.setText('上下文窗口' if zh else 'Context window')
        self.ai_context_window.setItemText(0, '自动识别（默认 128K）' if zh else 'Auto-detect (default 128K)')
        self.ai_context_window.setToolTip(
            '配置模型的最大上下文窗口（tokens）；默认自动识别（约 128K），若服务端返回超长错误会自动降档压缩。'
            if zh else
            'Configured model context window in tokens; defaults to auto-detect (128K) with automatic downshift on overflow.'
        )
        self.ai_agent_capability.setToolTip(
            '仅按此处的明确声明选择请求协议；探测不会自动改变能力。unknown 不会启用工具调用。'
            if zh else
            'Only this explicit declaration selects the request protocol; probing never changes it. unknown keeps tools off.'
        )
        self.ai_agent_reasoning_fields_label.setText('可展示推理字段' if zh else 'Displayable reasoning fields')
        self.ai_agent_reasoning_fields.setToolTip(
            '仅填写网关文档明确返回的字段名，多个字段用英文逗号分隔；不会从正文猜测。'
            if zh else
            'Enter only field names documented by the gateway, separated by commas; prose is never guessed as reasoning.'
        )
        self.ai_agent_reasoning_fields.setPlaceholderText(
            'reasoning_content, reasoning_summary' if zh else
            'reasoning_content, reasoning_summary'
        )
        self.ai_agent_deadline_seconds_label.setText('Agent 连续无响应超时' if zh else 'Agent idle timeout')
        self.ai_agent_deadline_seconds.setToolTip('等待首个响应或后续数据的最长间隔；收到数据后重新计时。' if zh else 'Maximum wait for the first or next response chunk.')
        self.ai_agent_max_turn_seconds_label.setText('Agent 单轮最长时间' if zh else 'Agent maximum turn duration')
        self.ai_agent_max_turn_seconds.setSuffix(' 秒' if zh else ' s')
        self.ai_agent_deadline_seconds.setSuffix(' 秒' if zh else ' s')
        self.ai_agent_max_reasoning_bytes_label.setText('推理摘要缓冲上限' if zh else 'Reasoning buffer limit')
        self.ai_agent_max_text_bytes_label.setText('正文缓冲上限' if zh else 'Text buffer limit')
        self.ai_agent_max_tool_argument_bytes_label.setText('工具参数上限' if zh else 'Tool argument limit')
        self.ai_agent_max_raw_buffer_bytes_label.setText('原始响应缓冲上限' if zh else 'Raw response buffer limit')
        self.ai_project_label.setText('项目包' if zh else 'Project pack')
        self.ai_skill_btn.setText('安装技能' if zh else 'Install skill')
        self.ai_scan_btn.setText('从 MyBatis XML 提取业务表名（可选）' if zh else 'Extract table names from MyBatis XML')
        self.ai_base_url_label.setText('Base URL' if zh else 'Base URL')
        self.ai_base_url.setToolTip(
            '可粘贴内网已验证的完整地址，例如 http://192.0.2.10:18002/v1/chat/completions'
            if zh else
            'Paste a working intranet Chat Completions URL; /chat/completions is stripped.'
        )
        self.ai_model_label.setText('模型' if zh else 'Model')
        self.ai_token_label.setText('API Key' if zh else 'API Key')
        self.ai_app_tag_label.setText('应用标签（可选）' if zh else 'App tag (optional)')
        self.ai_app_tag.setToolTip('对应请求头 X-LLM-Application-Tag；网关不要求则留空')
        self.ai_timeout_label.setText('超时' if zh else 'Timeout')
        self.ai_ssl_label.setText('HTTPS 证书' if zh else 'TLS verify')
        self.ai_ssl_verify.setText('校验（内网自签可关）' if zh else 'Verify (off for self-signed)')
        self.ai_supports_vision_label.setText('视觉能力' if zh else 'Vision')
        self.ai_supports_vision.setText('支持图片输入（多模态）' if zh else 'Supports image input (multimodal)')
        self.ai_supports_vision.setToolTip('勾选后允许在模型对话中添加图片附件' if zh else 'Allow image attachments in Model Chat')
        self.ai_probe_btn.setText('探测' if zh else 'Probe')
        self.ai_enable_native_tools_btn.setText('一键启用原生工具并保存' if zh else 'Enable native tools & save')
        self.ai_save_btn.setText('保存模型与响应设置' if zh else 'Save model and response')
        self.ai_save_btn.setToolTip(
            '只保存当前选中的模型服务商及响应设置，不应用一般偏好。'
            if zh else
            'Saves the selected model provider and response settings only; general preferences are applied separately.'
        )
        self.ai_save_btn.setText('保存模型与响应设置' if zh else 'Save model and response')
        self._set_ai_advanced_visible(self.ai_advanced_toggle.isChecked())
        self._refresh_ai_provider_surface()
        self._schedule_ai_provider_control_fit()
        self.ai_note.setText(
            '聊天记录以明文保存在本机 data 目录，请勿输入密码、Token、客户隐私或生产敏感数据。'
            'SQL 控制台使用默认配置；模型对话可切换任一启用配置。Agent 能力和推理字段只按本页明确选择保存，unknown 不会自动变成原生工具。'
            '本区“保存”独立写入模型和响应设置；底部“保存一般偏好”只保存一般偏好与日报提醒，不会覆盖正在编辑的模型草稿。'
            if zh else
            'Chats are stored as plain JSON in local data/. Do not paste secrets. '
            'SQL Console uses the default config; Model Chat can switch any enabled config. '
            'Agent capability and reasoning fields are saved only from this form; unknown never becomes native tools automatically. '
            'This section saves model and response settings independently; the bottom general-preferences action covers preferences and reminders without replacing an active model draft.'
        )
