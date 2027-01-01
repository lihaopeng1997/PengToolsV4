# -*- coding: utf-8 -*-
"""统一弹窗体系：确认 / 通知 / 退出选择。

设计原则（Fluent 2 / Material 3 思路）：
- 标题直接表达核心决定，不空泛
- 动作数量少、按钮语义直接
- 危险操作与普通通知层级分明
- 默认焦点落在安全动作上

API：confirm_action / show_* / offer_next_steps；
ask_close_action → (action, dont_ask) 或 None。
"""

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QGraphicsDropShadowEffect,
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QScrollArea,
)
import os
import random

from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry, size_dialog_button
from ui.icons import make_badge_label, apply_icon


_MAX_CONFIRM_PREVIEW_CHARS = 32 * 1024
_DELETE_CONFIRM_HINTS = (
    '删除', '删掉', '清空', '移除', '销毁', '丢弃',
    'delete', 'remove', 'clear', 'discard', 'drop', 'purge',
)


def _is_delete_confirmation(confirm_text, title) -> bool:
    if confirm_text is None:
        return True
    combined = f'{confirm_text or ""} {title or ""}'.casefold()
    return any(hint in combined for hint in _DELETE_CONFIRM_HINTS)


def _measure_wrapped_text_height(label: QLabel, text: str, max_width: int) -> int:
    """Estimate wrapped QLabel height robustly across Windows DirectWrite & DPI scales."""
    label.ensurePolished()
    safe_w = max(140, int(max_width))
    fm = label.fontMetrics()
    line_h = max(22, fm.lineSpacing() + 2, fm.height() + 4)
    hfw = label.heightForWidth(safe_w)
    flags = int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    rect_h = fm.boundingRect(0, 0, safe_w, 10000, flags, str(text or '')).height()
    # DirectWrite/CJK font ascent+descent on Windows often renders slightly taller than
    # single-pass heightForWidth; add a small vertical cushion so short notices never clip.
    base_h = max(line_h, hfw, rect_h)
    cushion = 12 if base_h > line_h else 8
    return base_h + cushion


def _add_scrollable_message(root, message, *, max_width=336, max_scroll_height=260):
    """Keep long notices readable without clipping or spawning scrollbars on short notices."""
    label = QLabel(message)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName('confirm-message')
    label.setWordWrap(True)
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    scroll = QScrollArea()
    scroll.setObjectName('confirm-message-scroll')
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setWidget(label)
    scroll.setStyleSheet('QScrollArea#confirm-message-scroll { background: transparent; border: none; }')
    if scroll.viewport() is not None:
        scroll.viewport().setObjectName('confirm-message-viewport')
        scroll.viewport().setAutoFillBackground(False)
        scroll.viewport().setStyleSheet('QWidget#confirm-message-viewport { background: transparent; }')
    root.addWidget(scroll, 1)
    text_height = _measure_wrapped_text_height(label, message, max_width)
    label.setMinimumHeight(text_height)
    visible_h = min(max_scroll_height, text_height + 4)
    scroll.setMinimumHeight(visible_h)
    scroll.setMaximumHeight(max_scroll_height)
    return scroll, visible_h


def _dialog_is_zh(parent):
    while parent is not None:
        language = getattr(parent, 'language', None)
        if language in ('en', 'zh'):
            return language == 'zh'
        parent = parent.parentWidget()
    return True


def _dialog_footer_min_width(footer_buttons, spacing: int = 8, *, chrome_margin: int = 76) -> int:
    """按底部所有按钮的实际未裁切宽度计算弹窗所需的最小总宽。"""
    if not footer_buttons:
        return 0
    total = 0
    for btn in footer_buttons:
        if btn is None:
            continue
        btn.ensurePolished()
        guard = getattr(btn, '_min_width_guard', None)
        if guard is not None:
            guard.sync()
        needed = max(btn.sizeHint().width(), btn.minimumWidth())
        total += needed
    return total + max(0, len(footer_buttons) - 1) * max(0, int(spacing)) + int(chrome_margin)


class _GlassPrismDialog(QDialog):
    """玻璃质感圆角弹窗基类：无系统硬边标题栏，带柔和阴影与可拖拽顶栏。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._drag_origin = None
        self.setObjectName('confirm-dialog')
        self.setProperty('glassDialog', True)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setModal(True)

    def _init_glass_shell(
        self,
        title: str,
        *,
        margins: tuple[int, int, int, int] = (18, 14, 18, 14),
        spacing: int = 10,
    ) -> QVBoxLayout:
        self.setWindowTitle(title)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 14)
        outer.setSpacing(0)

        shell = QFrame(self)
        shell.setObjectName('glass-dialog-shell')
        shadow = QGraphicsDropShadowEffect(shell)
        shadow.setBlurRadius(26)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(52, 42, 108, 42))
        shell.setGraphicsEffect(shadow)
        outer.addWidget(shell)

        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)

        titlebar = QFrame(shell)
        titlebar.setObjectName('glass-dialog-titlebar')
        titlebar.setFixedHeight(36)
        tb_layout = QHBoxLayout(titlebar)
        tb_layout.setContentsMargins(16, 0, 10, 0)
        tb_layout.setSpacing(8)
        tb_title = QLabel(title, titlebar)
        tb_title.setObjectName('glass-dialog-title')
        tb_layout.addWidget(tb_title, 1)
        close_btn = QPushButton('×', titlebar)
        close_btn.setObjectName('glass-dialog-close')
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.clicked.connect(self.reject)
        tb_layout.addWidget(close_btn, 0)
        shell_layout.addWidget(titlebar)
        self._glass_titlebar = titlebar

        body = QFrame(shell)
        body.setObjectName('glass-dialog-body')
        body.setStyleSheet('QFrame#glass-dialog-body { background: transparent; border: none; }')
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(*margins)
        body_layout.setSpacing(spacing)
        shell_layout.addWidget(body, 1)
        return body_layout

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            tb = getattr(self, '_glass_titlebar', None)
            if tb is not None and tb.geometry().contains(
                tb.parentWidget().mapFrom(self, event.position().toPoint())
            ):
                self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_origin = None
        super().mouseReleaseEvent(event)

    def done(self, result):
        anim = getattr(self, '_enter_anim', None)
        if anim is not None:
            try:
                anim.stop()
            except RuntimeError:
                pass
        super().done(result)


class ConfirmActionDialog(_GlassPrismDialog):
    """危险/确认操作：取消在左、确认在右，默认焦点永远在取消。"""

    def __init__(self, title, message, confirm_text=None, parent=None, danger=True,
                 scope_text=''):
        super().__init__(parent)
        self.scope_all = False
        zh = _dialog_is_zh(parent)
        msg_text = str(message or '')
        is_long_preview = ('\n' in msg_text) or (len(msg_text) > 220) or bool(scope_text)
        is_delete = _is_delete_confirmation(confirm_text, title)
        clamp_dialog_geometry(self, 560 if is_long_preview else 424, min_width=384, min_height=188)
        root = self._init_glass_shell(title, margins=(18, 14, 18, 14), spacing=10)

        header_band = QFrame(self)
        header_band.setObjectName('dialog-header')
        header = QHBoxLayout(header_band)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        badge_kind = 'danger' if (danger and is_delete) else ('warning' if danger else 'info')
        badge = make_badge_label(badge_kind, size=32, icon_size=17)
        header.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        title_wrap = QVBoxLayout()
        title_wrap.setSpacing(2)
        title_label = QLabel(title)
        title_label.setTextFormat(Qt.TextFormat.PlainText)
        title_label.setObjectName('confirm-title')
        title_label.setWordWrap(True)
        title_wrap.addWidget(title_label)
        if danger or scope_text:
            role_hint = QLabel('此操作需二次确认 · 默认焦点在「取消」' if zh else 'Confirmation required · Cancel is selected by default')
            role_hint.setObjectName('field-hint')
            title_wrap.addWidget(role_hint)
        header.addLayout(title_wrap, 1)
        root.addWidget(header_band)

        card = QFrame()
        card.setObjectName('confirm-card')
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 10, 12, 10)
        if is_long_preview:
            preview_text = msg_text
            if len(preview_text) > _MAX_CONFIRM_PREVIEW_CHARS:
                suffix = (
                    f'\n\n……（预览已截断，完整内容共 {len(msg_text):,} 字符）'
                    if zh else
                    f'\n\n... (preview truncated; total {len(msg_text):,} chars)'
                )
                preview_text = preview_text[:_MAX_CONFIRM_PREVIEW_CHARS] + suffix
            preview_view = QPlainTextEdit(card)
            preview_view.setObjectName('confirm-preview')
            preview_view.setReadOnly(True)
            preview_view.setUndoRedoEnabled(False)
            preview_view.setFrameShape(QFrame.Shape.NoFrame)
            preview_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
            try:
                from ui.design_system import mono_font
                preview_view.setFont(mono_font())
            except Exception:
                pass
            preview_view.setPlainText(preview_text)
            preview_view.setMinimumHeight(140)
            preview_view.setMaximumHeight(280)
            card_layout.addWidget(preview_view)
            self.message_scroll = preview_view
            root.addWidget(card, 1)
            message_label = None
        else:
            message_label = QLabel(msg_text)
            message_label.setTextFormat(Qt.TextFormat.PlainText)
            message_label.setObjectName('confirm-message')
            message_label.setWordWrap(True)
            message_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            card_layout.addWidget(message_label)
            self.message_scroll = QScrollArea()
            self.message_scroll.setObjectName('confirm-message-scroll')
            self.message_scroll.setWidgetResizable(True)
            self.message_scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.message_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.message_scroll.setStyleSheet(
                'QScrollArea#confirm-message-scroll { background: transparent; border: none; }'
            )
            if self.message_scroll.viewport() is not None:
                self.message_scroll.viewport().setObjectName('confirm-message-viewport')
                self.message_scroll.viewport().setAutoFillBackground(False)
                self.message_scroll.viewport().setStyleSheet(
                    'QWidget#confirm-message-viewport { background: transparent; }'
                )
            self.message_scroll.setWidget(card)
            root.addWidget(self.message_scroll, 1)

        footer = QFrame(self)
        footer.setObjectName('dialog-footer')
        buttons = QHBoxLayout(footer)
        buttons.setContentsMargins(0, 4, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch()
        footer_buttons = []
        self.cancel_button = QPushButton('取消' if zh else 'Cancel')
        size_dialog_button(self.cancel_button, 'secondary')
        self.cancel_button.setObjectName('confirm-cancel')
        self.cancel_button.setDefault(True)
        self.cancel_button.setAutoDefault(True)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        footer_buttons.append(self.cancel_button)
        if scope_text:
            # Optional third choice: approve every similar action this session.
            self.scope_button = QPushButton(scope_text)
            size_dialog_button(self.scope_button, 'secondary')
            self.scope_button.setObjectName('confirm-scope-all')
            self.scope_button.setAutoDefault(False)
            self.scope_button.setDefault(False)
            self.scope_button.clicked.connect(self._accept_scope_all)
            buttons.addWidget(self.scope_button)
            footer_buttons.append(self.scope_button)
        self.confirm_button = QPushButton(confirm_text if confirm_text is not None else ('确认删除' if zh else 'Confirm deletion'))
        size_dialog_button(
            self.confirm_button,
            'danger' if danger else 'primary',
        )
        if danger:
            self.confirm_button.setObjectName('btn-danger')
            if is_delete:
                try:
                    from ui.icons import apply_icon
                    apply_icon(self.confirm_button, 'delete', 16)
                except Exception:
                    pass
        else:
            self.confirm_button.setObjectName('primary-btn')
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.setDefault(False)
        self.confirm_button.clicked.connect(self.accept)
        buttons.addWidget(self.confirm_button)
        footer_buttons.append(self.confirm_button)
        root.addWidget(footer)
        self.cancel_button.setFocus()
        self.ensurePolished()
        footer_needed = _dialog_footer_min_width(footer_buttons, buttons.spacing(), chrome_margin=76)
        base_w = 560 if is_long_preview else (420 if len(msg_text) > 90 else 390)
        target_w = max(base_w, footer_needed)
        if is_long_preview:
            line_count = max(1, min(16, msg_text.count('\n') + 1))
            preview_h = max(140, min(260, line_count * 19 + 24))
            self.message_scroll.setMinimumHeight(preview_h)
            self.message_scroll.setMaximumHeight(280)
            natural_height = 88 + max(40, header_band.sizeHint().height()) + preview_h + 24 + 44
        else:
            text_width = max(160, target_w - 24 - 2 - 36 - 26 - 8)
            text_height = _measure_wrapped_text_height(message_label, msg_text, text_width)
            message_label.setMinimumHeight(text_height)
            card_h = text_height + 24
            card.setMinimumHeight(card_h)
            visible_scroll = min(240, card_h)
            self.message_scroll.setMinimumHeight(visible_scroll)
            self.message_scroll.setMaximumHeight(260)
            natural_height = 104 + max(34, header_band.sizeHint().height()) + 10 + visible_scroll + 10 + 44
        if self.layout() is not None:
            self.layout().activate()
            natural_height = max(natural_height, self.layout().totalHeightForWidth(target_w))
        clamp_dialog_geometry(self, target_w, natural_height, min_width=min(target_w, max(384, footer_needed)), min_height=188)

    def _accept_scope_all(self):
        self.scope_all = True
        self.accept()

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)


class _CloseOptionCard(QFrame):
    """可键盘聚焦的选择卡片：一点即选，不再二次确认。"""

    clicked = pyqtSignal()

    def __init__(self, icon_role, title_text, tip_text, object_name, parent=None, icon_tint=None):
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 14, 16, 14)
        layout.setSpacing(12)

        badge = QLabel()
        badge.setObjectName('close-option-badge')
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(36, 36)
        from ui.icons import icon_pixmap, status_icon_tint
        # 徽章底为有色，图标用 ON_STATUS / 主题对比色
        tint = icon_tint or status_icon_tint('info')
        pix = icon_pixmap(icon_role, 20, tint)
        if not pix.isNull():
            badge.setPixmap(pix)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)
        title = QLabel(title_text)
        title.setObjectName('close-option-title')
        tip = QLabel(tip_text)
        tip.setObjectName('close-option-tip')
        tip.setWordWrap(True)
        text_col.addWidget(title)
        text_col.addWidget(tip)
        layout.addLayout(text_col, 1)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class CloseActionDialog(QDialog):
    """关闭主窗口决策：隐藏托盘 / 退出；可勾选「不再提示」。

    幽默版：随机展示一条贴合接口排查场景的搞笑提示语。
    """

    _FUNNY_LINES_ZH = [
        '接口还没排查完，你就要跑了？\n跑得了和尚跑不了报文啊！',
        '别走啊！你的 Bug 还在等你修呢，它说它想你了！',
        '500 个请求里还有 499 个没看，确定要辜负它们吗？',
        '你的报文们在哭泣：「主人，别丢下我们！」',
        '再排查一个接口嘛，就一个！好不好嘛～',
        'Exit？这个单词太伤感情了，要不要改成 Stay？',
        '确认退出？所有未保存的排查记录将化作一道彩虹飞走～',
        '接口排查工具申请添加你为好友，验证消息：别走！',
        '你忍心让你的 200 OK 变成 404 Not Found 吗？',
        'Bug 们正在开派对庆祝你离开，确定要走吗？',
    ]
    _FUNNY_LINES_EN = [
        'Your API bugs are waving goodbye... with middle fingers.',
        '500 requests? You\'ve only checked 1. Quitter!',
        'Exit? How about "Strategic Retreat" instead?',
        'Your packets are crying in the corner right now.',
        'One more API, just one! Pretty please?',
    ]

    def __init__(self, language='zh', default_action='minimize', parent=None):
        super().__init__(parent)
        self._result = None
        zh = language == 'zh'
        self.setObjectName('confirm-dialog')
        try:
            from config import APP_NAME
        except Exception:
            APP_NAME = 'PengToolsHub'
        self.setWindowTitle(f'关闭 {APP_NAME}？' if zh else f'Close {APP_NAME}?')
        self.setModal(True)
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        # —— 幽默提示语（随机一条）——
        lines = self._FUNNY_LINES_ZH if zh else self._FUNNY_LINES_EN
        funny = QLabel(random.choice(lines))
        funny.setObjectName('confirm-message')
        funny.setWordWrap(True)
        root.addWidget(funny)

        self.dont_ask_check = QCheckBox(
            '关闭时不再提示' if zh else "Don't ask again"
        )
        self.dont_ask_check.setObjectName('close-dont-ask')
        root.addWidget(self.dont_ask_check)

        # —— 三个操作在同一行，按内容宽度排列 ——
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        btn_row.addStretch()

        self.cancel_button = QPushButton('取消' if zh else 'Cancel')
        size_dialog_button(self.cancel_button, 'ghost')
        self._compact_close_button(self.cancel_button)
        self.cancel_button.setObjectName('confirm-cancel')
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_button)

        self.minimize_button = QPushButton('隐藏' if zh else 'Hide')
        size_dialog_button(self.minimize_button, 'secondary')
        self._compact_close_button(self.minimize_button)
        self.minimize_button.setObjectName('confirm-cancel')
        self.minimize_button.clicked.connect(lambda: self._choose('minimize'))
        btn_row.addWidget(self.minimize_button)

        self.exit_button = QPushButton('退出软件' if zh else 'Exit')
        size_dialog_button(self.exit_button, 'danger')
        self._compact_close_button(self.exit_button)
        self.exit_button.setObjectName('btn-danger')
        self.exit_button.clicked.connect(lambda: self._choose('exit'))
        btn_row.addWidget(self.exit_button)
        root.addLayout(btn_row)

        # Keep the usual dialog compact, expanding only when the real minimum
        # content width at a larger font requires it. The layout's height-for-
        # width includes any wrapping in the selected message.
        self.ensurePolished()
        target_width = min(440, max(280, self.minimumSizeHint().width()))
        width, _ = clamp_dialog_geometry(self, target_width, min_width=280)
        root.activate()
        height = max(self.minimumSizeHint().height(), root.totalHeightForWidth(width))
        clamp_dialog_geometry(self, width, height, min_width=280)

        # 默认焦点落在安全控件：隐藏；若默认动作为退出，则落在取消
        if default_action == 'exit':
            self.cancel_button.setAutoDefault(True)
            self.cancel_button.setDefault(True)
            self.cancel_button.setFocus()
        else:
            self.minimize_button.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)

    @staticmethod
    def _compact_close_button(button):
        """Trim horizontal padding for this dialog without changing shared buttons."""
        button.setMinimumWidth(0)
        button.setStyleSheet('QPushButton { padding-left: 4px; padding-right: 4px; }')

    def _choose(self, action):
        self._result = action
        self.accept()

    def selected_action(self):
        return self._result

    def dont_ask_again(self):
        return bool(self.dont_ask_check.isChecked())


class AppNoticeDialog(_GlassPrismDialog):
    """统一成功 / 提示 / 警告弹窗：紧凑对齐，短提示清晰完整、长错误自动滚动。"""

    def __init__(self, title, message, kind='info', parent=None, button_text=None):
        super().__init__(parent)
        msg_str = str(message or '').strip()
        is_long = len(msg_str) > 85 or '\n' in msg_str
        target_w = 480 if is_long else 436
        clamp_dialog_geometry(self, target_w, min_width=396, min_height=196)
        root = self._init_glass_shell(title, margins=(18, 16, 18, 16), spacing=12)

        body_row = QHBoxLayout()
        body_row.setContentsMargins(0, 0, 0, 0)
        body_row.setSpacing(12)
        badge = make_badge_label(
            kind if kind in ('info', 'success', 'warning', 'error') else 'info',
            size=32,
            icon_size=17,
        )
        body_row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

        content_col = QVBoxLayout()
        content_col.setContentsMargins(0, 1, 0, 0)
        content_col.setSpacing(6)
        title_label = QLabel(title)
        title_label.setObjectName('confirm-title')
        title_label.setWordWrap(True)
        content_col.addWidget(title_label)
        text_height = 0
        # 扣除：外层阴影边距(24) + 壳边框(2) + 内边距(36) + 图标(32) + 间距(12) + 富余(10)
        msg_max_w = max(180, target_w - 116)
        if msg_str:
            self.ensurePolished()
            self.message_scroll, text_height = _add_scrollable_message(
                content_col,
                msg_str,
                max_width=msg_max_w,
                max_scroll_height=260,
            )
        body_row.addLayout(content_col, 1)
        root.addLayout(body_row, 1)

        footer = QFrame(self)
        footer.setObjectName('dialog-footer')
        buttons = QHBoxLayout(footer)
        buttons.setContentsMargins(0, 4, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch()
        self.ok_button = QPushButton(button_text if button_text is not None else ('知道了' if _dialog_is_zh(parent) else 'OK'))
        size_dialog_button(self.ok_button, 'primary')
        self.ok_button.setObjectName('primary-btn')
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        buttons.addWidget(self.ok_button)
        root.addWidget(footer)
        self.ok_button.setFocus()
        self.ensurePolished()
        footer_needed = _dialog_footer_min_width([self.ok_button], buttons.spacing(), chrome_margin=76)
        target_w = max(target_w, footer_needed)
        title_h = max(24, title_label.heightForWidth(msg_max_w), title_label.sizeHint().height())
        content_h = max(36, title_h + (6 + text_height if msg_str else 0))
        footer_h = max(36, footer.sizeHint().height())
        # 外层边距(26) + 边框(2) + 标题栏(36) + body 上下边距(32) + spacing(12) + 富余(10) = 118
        natural_h = 118 + content_h + footer_h
        if self.layout() is not None:
            self.layout().activate()
            natural_h = max(natural_h, self.layout().totalHeightForWidth(target_w))
        clamp_dialog_geometry(self, target_w, natural_h, min_width=max(396, footer_needed), min_height=196)

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)


def confirm_action(parent, title, message, confirm_text=None, danger=True, scope_text=''):
    dialog = ConfirmActionDialog(
        title, message, confirm_text, parent, danger=danger, scope_text=scope_text
    )
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def confirm_action_scoped(parent, title, message, confirm_text=None, danger=True,
                          scope_text=''):
    """Like confirm_action, and also reports "allow for this session"."""
    dialog = ConfirmActionDialog(
        title, message, confirm_text, parent, danger=danger, scope_text=scope_text
    )
    try:
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        return accepted, bool(dialog.scope_all)
    finally:
        dialog.deleteLater()


def ask_close_action(parent, language='zh', default_action='minimize'):
    """返回 (action, dont_ask_again)；取消返回 None。

    action: 'minimize' | 'exit'
    dont_ask_again: bool — 为 True 时调用方应写入 settings 并关闭询问。
    """
    dialog = CloseActionDialog(language=language, default_action=default_action, parent=parent)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        action = dialog.selected_action()
        if action not in ('minimize', 'exit'):
            return None
        return action, dialog.dont_ask_again()
    finally:
        dialog.deleteLater()


def show_info(parent, title, message, kind='info', button_text=None):
    dialog = AppNoticeDialog(title, message, kind=kind, parent=parent, button_text=button_text)
    try:
        return dialog.exec()
    finally:
        dialog.deleteLater()


def show_success(parent, title, message, button_text=None):
    return show_info(parent, title, message, kind='success', button_text=button_text)


def show_warning(parent, title, message, button_text=None):
    return show_info(parent, title, message, kind='warning', button_text=button_text)


def show_error(parent, title, message, button_text=None):
    return show_info(parent, title, message, kind='error', button_text=button_text)


class UnexpectedErrorDialog(_GlassPrismDialog):
    """全局兜底意外错误弹窗：统一 Prism 风格，展示脱敏摘要与一键打开日志目录。"""

    def __init__(self, log_dir='', summary='', parent=None):
        super().__init__(parent)
        self._log_dir = str(log_dir or '').strip()
        self._summary = str(summary or '').strip()

        target_w = 484
        clamp_dialog_geometry(self, target_w, min_width=404, min_height=228)

        root = self._init_glass_shell('发生意外错误', margins=(18, 14, 18, 14), spacing=12)

        # 头部：Prism 错误圆标 + 温和标题 + 说明
        header_band = QFrame(self)
        header_band.setObjectName('dialog-header')
        header = QHBoxLayout(header_band)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        badge = make_badge_label('error', size=32, icon_size=17)
        header.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

        title_wrap = QVBoxLayout()
        title_wrap.setSpacing(3)
        title_label = QLabel('程序刚才遇到一点小状况')
        title_label.setObjectName('confirm-title')
        title_label.setWordWrap(True)
        title_wrap.addWidget(title_label)

        subtitle = QLabel('详细堆栈已自动写入本地日志，通常不会影响已保存的数据。')
        subtitle.setObjectName('field-hint')
        subtitle.setWordWrap(True)
        title_wrap.addWidget(subtitle)
        header.addLayout(title_wrap, 1)
        root.addWidget(header_band)

        # 详情卡片：异常摘要 + 日志目录（可鼠标选中复制）
        if self._summary or self._log_dir:
            from ui.theme_manager import ThemeManager
            tm = ThemeManager.instance()
            muted = tm.token('TEXT_MUTED')
            border = tm.token('BORDER')

            card = QFrame(self)
            card.setObjectName('confirm-card')
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 10, 12, 10)
            card_layout.setSpacing(6)

            if self._summary:
                sum_cap = QLabel('异常摘要')
                sum_cap.setStyleSheet(
                    f'color: {muted}; font-size: 11px; font-weight: 600; background: transparent;'
                )
                card_layout.addWidget(sum_cap)
                sum_val = QLabel(self._summary)
                sum_val.setObjectName('confirm-message')
                sum_val.setWordWrap(True)
                sum_val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                card_layout.addWidget(sum_val)

            if self._summary and self._log_dir:
                divider = QFrame(card)
                divider.setFixedHeight(1)
                divider.setStyleSheet(f'background: {border}; border: none;')
                card_layout.addWidget(divider)

            if self._log_dir:
                dir_cap = QLabel('日志目录')
                dir_cap.setStyleSheet(
                    f'color: {muted}; font-size: 11px; font-weight: 600; background: transparent;'
                )
                card_layout.addWidget(dir_cap)
                dir_val = QLabel(self._log_dir)
                dir_val.setObjectName('confirm-message')
                dir_val.setWordWrap(True)
                dir_val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                card_layout.addWidget(dir_val)

            root.addWidget(card)

        # 底部操作区：左侧辅助动作（打开日志目录 / 复制摘要），右侧主动作（知道了）
        footer = QFrame(self)
        footer.setObjectName('dialog-footer')
        buttons = QHBoxLayout(footer)
        buttons.setContentsMargins(0, 2, 0, 0)
        buttons.setSpacing(8)

        self.open_log_button = None
        if self._log_dir:
            self.open_log_button = QPushButton('打开日志目录')
            size_dialog_button(self.open_log_button, 'secondary')
            self.open_log_button.setObjectName('confirm-cancel')
            self.open_log_button.setAutoDefault(False)
            self.open_log_button.clicked.connect(self._open_log_dir)
            buttons.addWidget(self.open_log_button)

        self.copy_button = None
        if self._summary:
            self.copy_button = QPushButton('复制摘要')
            size_dialog_button(self.copy_button, 'secondary')
            self.copy_button.setObjectName('confirm-cancel')
            self.copy_button.setAutoDefault(False)
            self.copy_button.clicked.connect(self._copy_summary)
            buttons.addWidget(self.copy_button)

        buttons.addStretch()

        self.ok_button = QPushButton('知道了')
        size_dialog_button(self.ok_button, 'primary')
        self.ok_button.setObjectName('primary-btn')
        self.ok_button.setDefault(True)
        self.ok_button.setAutoDefault(True)
        self.ok_button.clicked.connect(self.accept)
        buttons.addWidget(self.ok_button)
        root.addWidget(footer)

        self.ok_button.setFocus()
        self.ensurePolished()
        footer_btns = [b for b in (self.open_log_button, self.copy_button, self.ok_button) if b is not None]
        footer_needed = _dialog_footer_min_width(footer_btns, buttons.spacing(), chrome_margin=88)
        target_w = max(target_w, footer_needed)
        if self.layout() is not None:
            self.layout().activate()
            natural_h = max(228, self.layout().totalHeightForWidth(target_w))
        else:
            root.activate()
            natural_h = max(228, root.totalHeightForWidth(target_w) + 68)
        clamp_dialog_geometry(self, target_w, natural_h, min_width=max(404, footer_needed), min_height=228)

    def _open_log_dir(self):
        if self._log_dir and os.path.isdir(self._log_dir):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._log_dir))

    def _copy_summary(self):
        cb = QApplication.clipboard()
        if cb is None:
            return
        lines = []
        if self._summary:
            lines.append(self._summary)
        if self._log_dir:
            lines.append(f'日志目录：{self._log_dir}')
        cb.setText('\n'.join(lines))
        if self.copy_button is not None:
            self.copy_button.setText('已复制')
            timer = getattr(self, '_copy_reset_timer', None)
            if timer is None:
                timer = QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(self._reset_copy_button_text)
                self._copy_reset_timer = timer
            timer.start(1800)

    def _reset_copy_button_text(self):
        if self.copy_button is not None:
            self.copy_button.setText('复制摘要')

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)


def show_unexpected_error_dialog(parent=None, log_dir='', summary=''):
    dialog = UnexpectedErrorDialog(log_dir=log_dir, summary=summary, parent=parent)
    return dialog.exec()


class NextStepDialog(_GlassPrismDialog):
    """懒人下一步：单次弹窗提供推荐操作，避免连环确认。"""

    def __init__(self, title, message, actions, parent=None, recommended=None):
        super().__init__(parent)
        self._result = None
        target_w = 424
        clamp_dialog_geometry(self, target_w, min_width=384, min_height=188)
        root = self._init_glass_shell(title, margins=(18, 14, 18, 14), spacing=8)

        header_band = QFrame(self)
        header_band.setObjectName('dialog-header')
        header_layout = QVBoxLayout(header_band)
        header_layout.setContentsMargins(0, 0, 0, 0)
        title_label = QLabel(title)
        title_label.setObjectName('confirm-title')
        title_label.setWordWrap(True)
        header_layout.addWidget(title_label)
        root.addWidget(header_band)

        text_height = 0
        if message:
            self.ensurePolished()
            self.message_scroll, text_height = _add_scrollable_message(
                root, message, max_width=max(180, target_w - 72),
            )

        footer = QFrame(self)
        footer.setObjectName('dialog-footer')
        button_row = QHBoxLayout(footer)
        button_row.setContentsMargins(0, 4, 0, 0)
        button_row.setSpacing(8)
        button_row.addStretch()
        later = QPushButton('稍后')
        size_dialog_button(later, 'ghost')
        later.setObjectName('confirm-cancel')
        later.setAutoDefault(False)
        later.clicked.connect(self.reject)
        button_row.addWidget(later)

        self._action_buttons = []
        has_recommended = recommended is not None and any(aid == recommended for aid, _lbl, _p in actions)
        primary_chosen = False
        for action_id, label, is_primary in actions:
            button = QPushButton(label)
            use_primary = (action_id == recommended) if has_recommended else bool(is_primary and not primary_chosen)
            role = 'primary' if use_primary else 'secondary'
            size_dialog_button(button, role)
            if role == 'primary':
                button.setObjectName('primary-btn')
                primary_chosen = True
            else:
                button.setObjectName('btn-secondary')
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, value=action_id: self._choose(value))
            button_row.addWidget(button)
            self._action_buttons.append(button)
            if use_primary:
                button.setDefault(True)
                button.setFocus()
        root.addWidget(footer)
        if not primary_chosen:
            later.setDefault(True)
            later.setFocus()
        self.ensurePolished()
        footer_buttons = [later, *self._action_buttons]
        footer_needed = _dialog_footer_min_width(footer_buttons, button_row.spacing(), chrome_margin=76)
        target_w = max(target_w, footer_needed)
        if message and hasattr(self, 'message_scroll') and self.message_scroll is not None:
            msg_lbl = self.message_scroll.widget()
            if isinstance(msg_lbl, QLabel):
                text_height = _measure_wrapped_text_height(msg_lbl, message, max(180, target_w - 72))
                msg_lbl.setMinimumHeight(text_height)
                visible_h = min(220, text_height + 4)
                self.message_scroll.setMinimumHeight(visible_h)
        natural_h = 114 + max(24, header_band.sizeHint().height()) + (8 + text_height if message else 0) + 8 + 40
        if self.layout() is not None:
            self.layout().activate()
            natural_h = max(natural_h, self.layout().totalHeightForWidth(target_w))
        clamp_dialog_geometry(self, target_w, natural_h, min_width=max(396, footer_needed), min_height=196)

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)

    def _choose(self, action_id):
        self._result = action_id
        self.accept()

    def selected_action(self):
        return self._result


def offer_next_steps(parent, title, message, actions, recommended=None):
    """显示下一步建议，返回 action_id 或 None（稍后/取消）。

    actions: [(action_id, label, is_primary), ...]
    """
    dialog = NextStepDialog(title, message, actions, parent=parent, recommended=recommended)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.selected_action()
    finally:
        dialog.deleteLater()


class HttpsCertConsentDialog(_GlassPrismDialog):
    """首次启用 HTTPS 抓包或手动安装根证书前的明确授权弹窗。"""

    def __init__(self, parent=None, language: str = 'zh', for_listen: bool = True):
        super().__init__(parent)
        zh = language == 'zh'
        title = '启用 HTTPS 抓包' if zh else 'Enable HTTPS Capture'
        clamp_dialog_geometry(self, max(584, self.sizeHint().width()), min_width=584)
        root = self._init_glass_shell(title, margins=(22, 18, 22, 18), spacing=14)

        header = QHBoxLayout()
        header.setSpacing(12)
        badge = make_badge_label('info', size=40, icon_size=22)
        header.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        title_wrap = QVBoxLayout()
        title_wrap.setSpacing(4)
        title_label = QLabel(title)
        title_label.setObjectName('confirm-title')
        title_label.setWordWrap(True)
        title_wrap.addWidget(title_label)
        role_hint = QLabel('安装前请阅读用途与安全说明 · 默认焦点在「取消」' if zh else 'Please review the purpose and security notice')
        role_hint.setObjectName('field-hint')
        title_wrap.addWidget(role_hint)
        header.addLayout(title_wrap, 1)
        root.addLayout(header)

        card = QFrame()
        card.setObjectName('confirm-card')
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 14, 16, 14)
        card_layout.setSpacing(8)

        desc_text = (
            'HTTPS 内容经过加密。为了查看请求头、请求体和响应内容，PengTools 需要让浏览器通过本机 127.0.0.1 代理，'
            '并信任一个仅用于本机抓包的 mitmproxy CA 证书。\n\n'
            '• 本地生成：证书生成并保存在本机，安装证书动作本身不会联网下载任何软件；\n'
            '• 信任范围：将写入“当前 Windows 用户”的受信任根证书库，仅用于解密通过本机代理的抓包流量；\n'
            '• 自动恢复：停止监听时会自动恢复原系统代理；\n'
            '• 随时移除：可在接口排查页面的「更多」菜单中随时一键移除该证书。\n\n'
            '注：不安装证书时不会启动会影响 HTTPS 浏览的抓包代理。'
            if zh else
            'HTTPS content is encrypted. To inspect request headers, body, and responses, '
            'PengTools routes traffic through a local 127.0.0.1 proxy and requires trusting a local mitmproxy CA certificate.\n\n'
            '• Local certificate: The certificate is generated and stored locally; no software is downloaded from the internet;\n'
            '• Scope: Added to Current User Trusted Root store, only decrypting traffic through local proxy;\n'
            '• Auto restore: System proxy is restored automatically when listening stops;\n'
            '• Removable anytime: You can remove the certificate anytime from the More menu.\n\n'
            'Note: Without installing the certificate, capture proxy affecting HTTPS traffic will not be started.'
        )
        msg_label = QLabel(desc_text)
        msg_label.setObjectName('confirm-message')
        msg_label.setWordWrap(True)
        msg_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        card_layout.addWidget(msg_label)
        root.addWidget(card)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch()

        self.cancel_button = QPushButton('取消' if zh else 'Cancel')
        size_dialog_button(self.cancel_button, 'secondary')
        self.cancel_button.setObjectName('confirm-cancel')
        self.cancel_button.setDefault(True)
        self.cancel_button.setAutoDefault(True)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)

        confirm_text = ('安装证书并开始' if for_listen else '安装证书') if zh else ('Install Certificate & Start' if for_listen else 'Install Certificate')
        self.confirm_button = QPushButton(confirm_text)
        size_dialog_button(self.confirm_button, 'primary')
        self.confirm_button.setObjectName('primary-btn')
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.setDefault(False)
        self.confirm_button.clicked.connect(self.accept)
        buttons.addWidget(self.confirm_button)

        root.addLayout(buttons)
        self.cancel_button.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)


def confirm_https_cert_consent(parent=None, language: str = 'zh', for_listen: bool = True) -> bool:
    dialog = HttpsCertConsentDialog(parent, language=language, for_listen=for_listen)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
