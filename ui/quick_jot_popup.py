# -*- coding: utf-8 -*-
"""极简「随手记」组件与全局独立浮窗（不依赖 panels，供全局热键、到点提醒与悬浮球复用）。"""
from __future__ import annotations

import ctypes
import os
import sys
from typing import Any, Callable

from PyQt6.QtCore import QEasingCurve, QEvent, QParallelAnimationGroup, QPoint, QPropertyAnimation, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QGuiApplication
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.design_system import apply_button
from ui.icons import apply_icon, brand_pixmap


FIELD_SPECS: tuple[tuple[str, str, str], ...] = (
    ('completed', '今日完成', 'Completed'),
    ('issues', '问题', 'Issues'),
    ('tomorrow', '明日计划', 'Tomorrow'),
    ('notes', '备注', 'Notes'),
)


class _QuickJotInput(QLineEdit):
    """Single-line fast capture input: Enter submits, Shift+Enter submits & stays, Tab cycles category, Esc closes."""

    submit_requested = pyqtSignal(bool)  # keep_open: bool
    cycle_field_requested = pyqtSignal(int)
    dismiss_requested = pyqtSignal()
    clicked_focus = pyqtSignal()

    def mousePressEvent(self, event):  # noqa: N802
        self.clicked_focus.emit()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            keep_open = bool(mods & Qt.KeyboardModifier.ShiftModifier)
            self.submit_requested.emit(keep_open)
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.dismiss_requested.emit()
            event.accept()
            return
        if key == Qt.Key.Key_Tab:
            self.cycle_field_requested.emit(1)
            event.accept()
            return
        if key == Qt.Key.Key_Backtab:
            self.cycle_field_requested.emit(-1)
            event.accept()
            return
        super().keyPressEvent(event)


class QuickJotWidget(QWidget):
    """Reusable Quick Jot surface for both standalone Spotlight popup and QuickPanel tab."""

    note_saved = pyqtSignal(dict)
    close_requested = pyqtSignal()
    open_daily_requested = pyqtSignal(str)
    snooze_requested = pyqtSignal(int)
    mute_today_requested = pyqtSignal()
    interact_activated = pyqtSignal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        close_on_enter: bool = True,
        language: str = 'zh',
        context_provider: Callable[[], dict[str, Any]] | None = None,
        add_note_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        delete_note_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        timestamp_toggle_handler: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._close_on_enter = bool(close_on_enter)
        self.language = language
        self._context_provider = context_provider
        self._add_note_handler = add_note_handler
        self._delete_note_handler = delete_note_handler
        self._timestamp_toggle_handler = timestamp_toggle_handler
        self._selected_field = 'completed'
        self._today_date = ''
        self._feedback_timer = QTimer(self)
        self._feedback_timer.setSingleShot(True)
        self._feedback_timer.setInterval(2000)
        self._feedback_timer.timeout.connect(self._clear_feedback)
        self._setup_ui()
        self.set_language(language)

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # 1. Scheduled reminder gentle banner (hidden by default)
        self.reminder_bar = QFrame()
        self.reminder_bar.setObjectName('quick-jot-reminder-bar')
        rem_layout = QHBoxLayout(self.reminder_bar)
        rem_layout.setContentsMargins(10, 6, 8, 6)
        rem_layout.setSpacing(6)
        self.reminder_label = QLabel()
        self.reminder_label.setObjectName('quick-jot-reminder-text')
        rem_layout.addWidget(self.reminder_label, 1)
        self.snooze_btn = QPushButton()
        self.snooze_btn.setObjectName('quick-jot-mini-btn')
        self.snooze_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.snooze_btn.clicked.connect(lambda: self.snooze_requested.emit(30))
        rem_layout.addWidget(self.snooze_btn)
        self.mute_btn = QPushButton()
        self.mute_btn.setObjectName('quick-jot-mini-btn')
        self.mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mute_btn.clicked.connect(self.mute_today_requested.emit)
        rem_layout.addWidget(self.mute_btn)
        self.reminder_bar.hide()
        root.addWidget(self.reminder_bar)

        # 2. Category pills + Timestamp toggle (clean single row, never overflows narrow QuickPanel)
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(5)
        self._field_buttons: dict[str, QPushButton] = {}
        for field_key, zh_label, _en_label in FIELD_SPECS:
            btn = QPushButton(zh_label)
            btn.setObjectName('quick-jot-pill')
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _checked=False, k=field_key: self.select_field(k))
            top_row.addWidget(btn)
            self._field_buttons[field_key] = btn
        self._field_buttons['completed'].setChecked(True)

        top_row.addStretch(1)

        self.ts_btn = QPushButton()
        self.ts_btn.setObjectName('quick-jot-ts-pill')
        self.ts_btn.setCheckable(True)
        self.ts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ts_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ts_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.ts_btn.toggled.connect(self._on_timestamp_toggled)
        top_row.addWidget(self.ts_btn)
        root.addLayout(top_row)

        # 3. Direct input row
        input_row = QHBoxLayout()
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.setSpacing(6)
        self.input_edit = _QuickJotInput()
        self.input_edit.setObjectName('quick-jot-input')
        self.input_edit.setMaxLength(480)
        self.input_edit.setClearButtonEnabled(True)
        self.input_edit.setMinimumHeight(34)
        self.input_edit.setMaximumHeight(34)
        self.input_edit.submit_requested.connect(self._submit_note)
        self.input_edit.cycle_field_requested.connect(self._cycle_field)
        self.input_edit.dismiss_requested.connect(self.close_requested.emit)
        self.input_edit.clicked_focus.connect(self.interact_activated.emit)
        input_row.addWidget(self.input_edit, 1)

        self.save_btn = QPushButton()
        apply_button(self.save_btn, 'primary', compact=True)
        self.save_btn.setFixedHeight(34)
        self.save_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.save_btn.clicked.connect(lambda: self._submit_note(not self._close_on_enter))
        input_row.addWidget(self.save_btn)
        root.addLayout(input_row)

        # 4. Quick chips (Active requirements & Yesterday's plan)
        self.chips_host = QWidget()
        self.chips_layout = QVBoxLayout(self.chips_host)
        self.chips_layout.setContentsMargins(0, 0, 0, 0)
        self.chips_layout.setSpacing(4)
        self.chips_host.hide()
        root.addWidget(self.chips_host)

        # 5. Today's logged items section
        list_head = QHBoxLayout()
        list_head.setContentsMargins(2, 2, 2, 0)
        list_head.setSpacing(6)
        self.today_title = QLabel()
        self.today_title.setObjectName('quick-jot-sec-title')
        list_head.addWidget(self.today_title)
        self.count_badge = QLabel('0')
        self.count_badge.setObjectName('quick-jot-count-badge')
        self.count_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        list_head.addWidget(self.count_badge)
        self.feedback_label = QLabel()
        self.feedback_label.setObjectName('quick-jot-feedback')
        list_head.addWidget(self.feedback_label)
        list_head.addStretch(1)
        self.open_daily_btn = QPushButton()
        self.open_daily_btn.setObjectName('quick-jot-link-btn')
        self.open_daily_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_daily_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.open_daily_btn.clicked.connect(lambda: self.open_daily_requested.emit(self._today_date))
        list_head.addWidget(self.open_daily_btn)
        root.addLayout(list_head)

        self.list_scroll = QScrollArea()
        self.list_scroll.setObjectName('quick-jot-scroll')
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_scroll.setMinimumHeight(96)
        if self._close_on_enter:
            self.list_scroll.setMaximumHeight(168)
        self.list_container = QWidget()
        self.list_container.setObjectName('quick-jot-list-body')
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(2, 2, 4, 2)
        self.list_layout.setSpacing(3)
        self.list_scroll.setWidget(self.list_container)
        root.addWidget(self.list_scroll, 1)

        # 6. Keyboard hint footer
        self.hint_label = QLabel()
        self.hint_label.setObjectName('quick-jot-hint')
        root.addWidget(self.hint_label)

        self._apply_local_styles()

    def _apply_local_styles(self) -> None:
        self.setStyleSheet(
            """
            QFrame#quick-jot-reminder-bar {
                background: #EDE9FE;
                border: 1px solid rgba(108, 88, 217, 0.28);
                border-radius: 9px;
            }
            QLabel#quick-jot-reminder-text {
                color: #4C1D95;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#quick-jot-mini-btn {
                background: rgba(255, 255, 255, 0.88);
                color: #5B21B6;
                border: 1px solid rgba(108, 88, 217, 0.25);
                border-radius: 11px;
                min-height: 22px;
                max-height: 22px;
                padding: 0 9px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#quick-jot-mini-btn:hover {
                background: #FFFFFF;
                border-color: #6C58D9;
            }
            QPushButton#quick-jot-pill {
                background: #F4F3F9;
                color: #5E5A72;
                border: 1px solid #E4E1EC;
                border-radius: 12px;
                min-height: 24px;
                max-height: 24px;
                padding: 0 9px;
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton#quick-jot-pill:hover {
                border-color: #B8AEE8;
                color: #3D3566;
            }
            QPushButton#quick-jot-pill:checked {
                background: #6C58D9;
                color: #FFFFFF;
                border-color: #6C58D9;
            }
            QPushButton#quick-jot-ts-pill {
                background: transparent;
                color: #6E6A82;
                border: 1px dashed #D5D0E3;
                border-radius: 12px;
                min-height: 24px;
                max-height: 24px;
                padding: 0 8px;
                font-size: 11px;
            }
            QPushButton#quick-jot-ts-pill:checked {
                background: #EDE9FE;
                color: #5B21B6;
                border: 1px solid #8B7AE8;
                font-weight: 600;
            }
            QLabel#quick-jot-count-badge {
                background: #E6F8F1;
                color: #047857;
                border-radius: 9px;
                padding: 1px 7px;
                font-size: 11px;
                font-weight: 700;
            }
            QLineEdit#quick-jot-input {
                background: #FFFFFF;
                color: #1F1D2E;
                border: 1.5px solid #CFC9E2;
                border-radius: 10px;
                min-height: 28px;
                max-height: 34px;
                padding: 0 11px;
                font-size: 13px;
            }
            QLineEdit#quick-jot-input:focus {
                border: 1.5px solid #6C58D9;
                background: #FFFFFF;
            }
            QPushButton#quick-jot-chip-req {
                background: #F6F4FC;
                color: #4A3E85;
                border: 1px solid #E0DAF3;
                border-radius: 11px;
                min-height: 22px;
                max-height: 22px;
                padding: 0 9px;
                font-size: 11px;
            }
            QPushButton#quick-jot-chip-req:hover {
                background: #EDE9FE;
                border-color: #6C58D9;
            }
            QPushButton#quick-jot-chip-plan {
                background: #ECFDF5;
                color: #065F46;
                border: 1px solid #A7F3D0;
                border-radius: 11px;
                min-height: 22px;
                max-height: 22px;
                padding: 0 9px;
                font-size: 11px;
            }
            QPushButton#quick-jot-chip-plan:hover {
                background: #D1FAE5;
                border-color: #059669;
            }
            QLabel#quick-jot-sec-title {
                color: #5E5A72;
                font-size: 11.5px;
                font-weight: 700;
            }
            QLabel#quick-jot-feedback {
                color: #059669;
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton#quick-jot-link-btn {
                background: transparent;
                color: #6C58D9;
                border: none;
                font-size: 11.5px;
                font-weight: 600;
                padding: 0 2px;
            }
            QPushButton#quick-jot-link-btn:hover {
                text-decoration: underline;
            }
            QScrollArea#quick-jot-scroll, QWidget#quick-jot-list-body {
                background: transparent;
            }
            QFrame#quick-jot-row {
                background: #F9F8FD;
                border: 1px solid #ECE9F4;
                border-radius: 8px;
            }
            QFrame#quick-jot-row:hover {
                background: #F3F0FB;
                border-color: #DCD5F0;
            }
            QLabel#quick-jot-row-tag {
                background: #EDE9FE;
                color: #5B21B6;
                border-radius: 5px;
                padding: 1px 5px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#quick-jot-row-text {
                color: #262438;
                font-size: 12px;
            }
            QPushButton#quick-jot-del-btn {
                background: transparent;
                color: #8E8A9E;
                border: none;
                border-radius: 5px;
                font-size: 13px;
                font-weight: 700;
                min-width: 20px;
                max-width: 20px;
                min-height: 20px;
                max-height: 20px;
            }
            QPushButton#quick-jot-del-btn:hover {
                background: #FEE2E2;
                color: #DC2626;
            }
            QLabel#quick-jot-empty {
                color: #8E8A9E;
                font-size: 11.5px;
                padding: 8px 4px;
            }
            QLabel#quick-jot-hint {
                color: #8E8A9E;
                font-size: 11px;
            }
            """
        )

    def set_language(self, language: str) -> None:
        self.language = language
        zh = language == 'zh'
        for field_key, zh_label, en_label in FIELD_SPECS:
            btn = self._field_buttons.get(field_key)
            if btn is not None:
                btn.setText(zh_label if zh else en_label)
        self.ts_btn.setText('⏱ 时间' if zh else '⏱ Time')
        self.ts_btn.setToolTip(
            '开启后自动在记录前附带 [HH:mm] 时间戳' if zh else 'Prepend [HH:mm] timestamp'
        )
        self.save_btn.setText('记录' if zh else 'Save')
        self.today_title.setText(
            ('今日已记（同步日报）' if self._close_on_enter else '今日已记')
            if zh else 'Logged Today'
        )
        self.open_daily_btn.setText(
            ('打开完整日报 →' if self._close_on_enter else '完整日报 →')
            if zh else 'Daily Report →'
        )
        self.snooze_btn.setText('30分钟后' if zh else 'Snooze 30m')
        self.mute_btn.setText('今日免打扰' if zh else 'Mute today')
        if self._close_on_enter:
            self.hint_label.setText(
                'Enter 秒存并收起 · Shift+Enter 存完连记下一条 · Tab 切分类 · Esc 关闭'
                if zh else
                'Enter: save & close · Shift+Enter: save & continue · Tab: category · Esc: close'
            )
        else:
            self.hint_label.setText(
                'Enter 秒存 · Tab 切换分类 · 点击需求胶囊自动带入前缀'
                if zh else
                'Enter: save · Tab: switch category · Click requirement chip to prefix'
            )
        self._update_placeholder()

    def _update_placeholder(self) -> None:
        zh = self.language == 'zh'
        placeholders = {
            'completed': ('直接输入今天做了什么，回车即存…', 'Type what you completed today, press Enter…'),
            'issues': ('记录遇到的问题、卡点或风险，回车即存…', 'Log an issue or blocker, press Enter…'),
            'tomorrow': ('记录明日待办计划，回车即存…', 'Jot down tomorrow plan, press Enter…'),
            'notes': ('随手记一条工作备注，回车即存…', 'Jot a quick work note, press Enter…'),
        }
        pair = placeholders.get(self._selected_field, placeholders['completed'])
        self.input_edit.setPlaceholderText(pair[0] if zh else pair[1])

    def select_field(self, field_key: str) -> None:
        if field_key not in self._field_buttons:
            field_key = 'completed'
        self._selected_field = field_key
        for k, btn in self._field_buttons.items():
            btn.setChecked(k == field_key)
        self._update_placeholder()
        self.input_edit.setFocus()

    def _cycle_field(self, delta: int) -> None:
        keys = [spec[0] for spec in FIELD_SPECS]
        try:
            idx = keys.index(self._selected_field)
        except ValueError:
            idx = 0
        next_key = keys[(idx + delta) % len(keys)]
        self.select_field(next_key)

    def show_reminder_banner(self, slot: str = 'evening') -> None:
        zh = self.language == 'zh'
        if slot == 'noon':
            text = '⏰ 午间小结 · 上午做了哪些事？随手记一笔吧' if zh else '⏰ Midday check-in · What did you work on?'
        else:
            text = '⏰ 到点记一笔 · 今天做了什么？敲一句回车就行' if zh else '⏰ Daily wrap-up · Jot what you did today'
        self.reminder_label.setText(text)
        self.reminder_bar.show()

    def hide_reminder_banner(self) -> None:
        self.reminder_bar.hide()

    def focus_input(self) -> None:
        self.input_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.input_edit.end(False)

    def _on_timestamp_toggled(self, checked: bool) -> None:
        if callable(self._timestamp_toggle_handler):
            try:
                self._timestamp_toggle_handler(bool(checked))
                return
            except Exception:
                pass
        try:
            from tools.daily_reports import load_reminder_settings, save_reminder_settings
            cfg = load_reminder_settings()
            cfg['quick_jot_timestamp'] = bool(checked)
            save_reminder_settings(cfg)
        except Exception:
            pass

    def _fetch_context(self) -> dict[str, Any]:
        if callable(self._context_provider):
            try:
                return dict(self._context_provider() or {})
            except Exception:
                pass
        from tools.daily_reports import quick_jot_context
        return quick_jot_context()

    def refresh_context(self) -> None:
        ctx = self._fetch_context()
        self._today_date = str(ctx.get('date') or '')
        self.ts_btn.blockSignals(True)
        self.ts_btn.setChecked(bool(ctx.get('with_timestamp', False)))
        self.ts_btn.blockSignals(False)

        items = list(ctx.get('today_items') or [])
        zh = self.language == 'zh'
        self.count_badge.setText(f'今日 {len(items)} 条' if zh else f'{len(items)} today')

        self._rebuild_chips(
            list(ctx.get('active_requirements') or []),
            list(ctx.get('yesterday_plans') or []),
        )
        self._rebuild_today_list(items)

    def _rebuild_chips(self, reqs: list[dict[str, Any]], plans: list[str]) -> None:
        while self.chips_layout.count():
            child = self.chips_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                while child.layout().count():
                    sub = child.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()

        if not reqs and not plans:
            self.chips_host.hide()
            return

        if reqs:
            req_row = QHBoxLayout()
            req_row.setContentsMargins(0, 0, 0, 0)
            req_row.setSpacing(5)
            max_chips = 4 if self._close_on_enter else 3
            for req in reqs[:max_chips]:
                short = str(req.get('short') or req.get('title') or '')
                prefix = str(req.get('prefix') or f'【{short}】')
                status = str(req.get('status') or '')
                chip = QPushButton(f'📌 {short}')
                chip.setObjectName('quick-jot-chip-req')
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                chip.setToolTip(f"点击带入需求前缀：{prefix}" + (f"（{status}）" if status else ""))
                chip.clicked.connect(lambda _c=False, p=prefix: self._insert_prefix(p))
                req_row.addWidget(chip)
            req_row.addStretch(1)
            self.chips_layout.addLayout(req_row)

        if plans:
            plan_row = QHBoxLayout()
            plan_row.setContentsMargins(0, 0, 0, 0)
            plan_row.setSpacing(5)
            max_plans = 2 if self._close_on_enter else 1
            for plan in plans[:max_plans]:
                short_p = plan if len(plan) <= 18 else (plan[:17] + '…')
                chip = QPushButton(f'📋 昨计: {short_p}')
                chip.setObjectName('quick-jot-chip-plan')
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                chip.setToolTip(f'点击填入昨日计划：{plan}')
                chip.clicked.connect(lambda _c=False, text=plan: self._fill_plan_text(text))
                plan_row.addWidget(chip)
            plan_row.addStretch(1)
            self.chips_layout.addLayout(plan_row)

        self.chips_host.show()

    def _insert_prefix(self, prefix: str) -> None:
        self.interact_activated.emit()
        current = self.input_edit.text()
        if current.startswith(prefix):
            self.input_edit.setText(current[len(prefix):].lstrip())
        elif current.startswith('【') and '】' in current:
            rest = current.split('】', 1)[1].lstrip()
            self.input_edit.setText(f'{prefix}{rest}')
        else:
            self.input_edit.setText(f'{prefix}{current}')
        self.focus_input()

    def _fill_plan_text(self, plan_text: str) -> None:
        self.interact_activated.emit()
        current = self.input_edit.text().strip()
        if not current:
            self.input_edit.setText(plan_text)
        elif plan_text not in current:
            self.input_edit.setText(f'{current} {plan_text}')
        self.focus_input()

    def _rebuild_today_list(self, items: list[dict[str, Any]]) -> None:
        while self.list_layout.count():
            child = self.list_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

        zh = self.language == 'zh'
        if not items:
            empty = QLabel(
                '今天还没有记录，在上方输入按 Enter 秒存' if zh else 'Nothing logged today yet — type above & press Enter'
            )
            empty.setObjectName('quick-jot-empty')
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            return

        for item in reversed(items):
            row = QFrame()
            row.setObjectName('quick-jot-row')
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 4, 5, 4)
            rl.setSpacing(6)
            tag = str(item.get('tag') or '')
            if tag:
                tag_lbl = QLabel(tag)
                tag_lbl.setObjectName('quick-jot-row-tag')
                rl.addWidget(tag_lbl)
            txt_lbl = QLabel(str(item.get('text') or ''))
            txt_lbl.setObjectName('quick-jot-row-text')
            txt_lbl.setWordWrap(True)
            txt_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
            rl.addWidget(txt_lbl, 1)

            del_btn = QPushButton('×')
            del_btn.setObjectName('quick-jot-del-btn')
            del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            del_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            del_btn.setToolTip('删除这条记录' if zh else 'Delete entry')
            del_btn.clicked.connect(lambda _c=False, it=dict(item): self._delete_item(it))
            rl.addWidget(del_btn)
            self.list_layout.addWidget(row)
        self.list_layout.addStretch(1)

    def _show_feedback(self, message: str, *, error: bool = False) -> None:
        self.feedback_label.setStyleSheet(
            f"color: {'#DC2626' if error else '#059669'}; font-size: 11.5px; font-weight: 600;"
        )
        self.feedback_label.setText(message)
        self._feedback_timer.start()

    def _clear_feedback(self) -> None:
        self.feedback_label.setText('')

    def _submit_note(self, keep_open: bool = False) -> None:
        text = self.input_edit.text().strip()
        if not text:
            self.focus_input()
            return
        payload = {
            'action': 'add_day_note',
            'date': self._today_date,
            'text': text,
            'field': self._selected_field,
            'with_timestamp': self.ts_btn.isChecked(),
        }
        if callable(self._add_note_handler):
            result = self._add_note_handler(payload)
        else:
            from tools import home_actions
            result = home_actions.handle(payload)

        if not isinstance(result, dict) or not result.get('ok'):
            err = str((result or {}).get('error') or '保存失败')
            self._show_feedback(err, error=True)
            return

        self.input_edit.clear()
        self.note_saved.emit(result)
        if self._close_on_enter and not keep_open:
            self.close_requested.emit()
            return

        zh = self.language == 'zh'
        self._show_feedback('✓ 已保存并同步' if zh else '✓ Saved & synced')
        self.refresh_context()
        self.focus_input()

    def _delete_item(self, item: dict[str, Any]) -> None:
        payload = {
            'action': 'delete_day_note',
            'date': self._today_date,
            'text': str(item.get('text') or ''),
            'field': str(item.get('field') or ''),
            'index': item.get('index'),
            'source': item.get('source') or 'report',
        }
        if callable(self._delete_note_handler):
            result = self._delete_note_handler(payload)
        else:
            from tools import home_actions
            result = home_actions.handle(payload)
        if isinstance(result, dict) and result.get('ok'):
            self.note_saved.emit(result)
            self.refresh_context()
        elif isinstance(result, dict) and result.get('error'):
            self._show_feedback(str(result['error']), error=True)


class QuickJotPopup(QWidget):
    """Spotlight-style independent floating Quick Jot popup + non-focus-stealing reminder card."""

    POPUP_WIDTH = 520

    def __init__(
        self,
        *,
        language: str = 'zh',
        context_provider: Callable[[], dict[str, Any]] | None = None,
        add_note_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        delete_note_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        open_daily_handler: Callable[[str], None] | None = None,
        reminder_action_handler: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(None)
        self.language = language
        self._open_daily_handler = open_daily_handler
        self._reminder_action_handler = reminder_action_handler
        self._current_slot = 'evening'
        self._gentle_mode = False
        self._drag_offset: QPoint | None = None
        self._anim_group: QParallelAnimationGroup | None = None
        self._closing_anim = False
        self._previous_fg_hwnd: int = 0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 16)
        outer.setSpacing(0)

        self.card = QFrame(self)
        self.card.setObjectName('quick-jot-popup-card')
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(26)
        shadow.setOffset(0, 7)
        shadow.setColor(QColor(38, 36, 56, 44))
        self.card.setGraphicsEffect(shadow)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(14, 11, 14, 12)
        card_layout.setSpacing(8)

        # Header bar (draggable)
        self.header = QWidget(self.card)
        head_l = QHBoxLayout(self.header)
        head_l.setContentsMargins(0, 0, 0, 2)
        head_l.setSpacing(7)
        self.logo = QLabel()
        self.logo.setFixedSize(20, 20)
        pix = brand_pixmap('floating', size=20, tint='#6C58D9')
        if not pix.isNull():
            self.logo.setPixmap(pix)
        head_l.addWidget(self.logo)

        self.title_label = QLabel()
        self.title_label.setObjectName('quick-jot-popup-title')
        head_l.addWidget(self.title_label)

        self.hotkey_badge = QLabel('Alt+Shift+D')
        self.hotkey_badge.setObjectName('quick-jot-hotkey-badge')
        head_l.addWidget(self.hotkey_badge)

        head_l.addStretch(1)

        self.close_btn = QPushButton()
        self.close_btn.setObjectName('floating-icon-btn')
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        apply_icon(self.close_btn, 'close', size=15)
        self.close_btn.clicked.connect(self.dismiss)
        head_l.addWidget(self.close_btn)
        card_layout.addWidget(self.header)

        self.jot = QuickJotWidget(
            self.card,
            close_on_enter=True,
            language=language,
            context_provider=context_provider,
            add_note_handler=add_note_handler,
            delete_note_handler=delete_note_handler,
        )
        self.jot.close_requested.connect(self.dismiss)
        self.jot.open_daily_requested.connect(self._on_open_daily)
        self.jot.snooze_requested.connect(self._on_snooze)
        self.jot.mute_today_requested.connect(self._on_mute_today)
        self.jot.interact_activated.connect(self._promote_gentle_focus)
        self.jot.note_saved.connect(self._on_note_saved_in_popup)
        card_layout.addWidget(self.jot)

        outer.addWidget(self.card)

        self.card.setStyleSheet(
            """
            QFrame#quick-jot-popup-card {
                background: rgba(253, 253, 255, 0.98);
                border: 1.5px solid rgba(108, 88, 217, 0.36);
                border-radius: 15px;
            }
            QLabel#quick-jot-popup-title {
                color: #1F1D2E;
                font-size: 13.5px;
                font-weight: 700;
            }
            QLabel#quick-jot-hotkey-badge {
                background: #F3F1FA;
                color: #6C58D9;
                border: 1px solid #E0DAF3;
                border-radius: 6px;
                padding: 1px 6px;
                font-size: 10.5px;
                font-weight: 600;
            }
            """
        )
        self.header.installEventFilter(self)
        self.set_language(language)

    def set_language(self, language: str) -> None:
        self.language = language
        zh = language == 'zh'
        self.title_label.setText('随手记 · 今天做了什么' if zh else 'Quick Jot · Today Work Log')
        self.close_btn.setToolTip('收起 (Esc)' if zh else 'Close (Esc)')
        self.jot.set_language(language)

    def set_hotkey_hint(self, spec: str) -> None:
        cleaned = str(spec or '').strip()
        self.hotkey_badge.setText(cleaned)
        self.hotkey_badge.setVisible(bool(cleaned))

    def _screen_geometry(self, ref_point: QPoint | None = None) -> QRect:
        pt = ref_point or QCursor.pos()
        screen = QGuiApplication.screenAt(pt) or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)

    def _remember_previous_foreground_win32(self) -> None:
        """记住唤出前的前台外部应用句柄；关闭随手记时交还焦点，避免 Windows 自动顶出主窗口。"""
        if sys.platform != 'win32':
            return
        try:
            user32 = ctypes.windll.user32
            fg_hwnd = int(user32.GetForegroundWindow() or 0)
            if not fg_hwnd:
                self._previous_fg_hwnd = 0
                return
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(pid))
            # 仅记录外部进程窗口；若唤出前原本就在本软件主窗口内，关闭后自然回到主窗口
            self._previous_fg_hwnd = fg_hwnd if int(pid.value) != os.getpid() else 0
        except Exception:
            self._previous_fg_hwnd = 0

    def _restore_previous_foreground_win32(self) -> None:
        prev = int(getattr(self, '_previous_fg_hwnd', 0) or 0)
        self._previous_fg_hwnd = 0
        if sys.platform != 'win32' or not prev:
            return
        try:
            user32 = ctypes.windll.user32
            if not user32.IsWindow(prev) or not user32.IsWindowVisible(prev) or user32.IsIconic(prev):
                return
            if not user32.SetForegroundWindow(prev):
                prev_tid = user32.GetWindowThreadProcessId(prev, None)
                cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
                attached = bool(prev_tid and prev_tid != cur_tid and user32.AttachThreadInput(cur_tid, prev_tid, True))
                try:
                    user32.SetForegroundWindow(prev)
                finally:
                    if attached:
                        user32.AttachThreadInput(cur_tid, prev_tid, False)
        except Exception:
            pass

    def _force_foreground_win32(self) -> None:
        if sys.platform != 'win32':
            return
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            fg_hwnd = user32.GetForegroundWindow()
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(fg_tid, cur_tid, False)
        except Exception:
            pass

    @staticmethod
    def _animations_enabled() -> bool:
        import os
        return os.environ.get('QT_QPA_PLATFORM') != 'offscreen'

    def _stop_animations(self) -> None:
        if self._anim_group is not None:
            try:
                self._anim_group.stop()
            except Exception:
                pass
            self._anim_group = None
        self._closing_anim = False

    def _animate_entrance(self, start_pos: QPoint, end_pos: QPoint, *, duration_ms: int = 175) -> None:
        self._stop_animations()
        if not self._animations_enabled():
            self.setWindowOpacity(1.0)
            self.move(end_pos)
            return
        self.setWindowOpacity(0.0)
        self.move(start_pos)
        group = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self, b'windowOpacity', group)
        fade.setDuration(duration_ms)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)

        glide = QPropertyAnimation(self, b'pos', group)
        glide.setDuration(duration_ms)
        glide.setStartValue(start_pos)
        glide.setEndValue(end_pos)
        glide.setEasingCurve(QEasingCurve.Type.OutCubic)

        group.addAnimation(fade)
        group.addAnimation(glide)
        self._anim_group = group
        group.start()

    def open_focused(self) -> None:
        """Open Spotlight-style centered popup with smooth glide-in and immediate input focus."""
        self._stop_animations()
        self._remember_previous_foreground_win32()
        self._gentle_mode = False
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        self.jot.hide_reminder_banner()
        self.jot.refresh_context()
        hotkey_text = self.jot._fetch_context().get('hotkey', '')
        self.set_hotkey_hint(str(hotkey_text or ''))

        self.setFixedWidth(self.POPUP_WIDTH)
        self.adjustSize()
        area = self._screen_geometry()
        x = max(area.left() + 8, area.left() + (area.width() - self.width()) // 2)
        y = max(area.top() + 8, area.top() + max(60, int(area.height() * 0.20)))
        end_pos = QPoint(x, y)
        start_pos = QPoint(x, max(area.top(), y - 10))

        self.move(start_pos if self._animations_enabled() else end_pos)
        self.show()
        self.raise_()
        self._force_foreground_win32()
        self.activateWindow()
        self._animate_entrance(start_pos, end_pos, duration_ms=165)
        QTimer.singleShot(0, self.jot.focus_input)

    def open_gentle_reminder(self, slot: str = 'evening', anchor_pos: QPoint | None = None) -> None:
        """Slide smoothly from right edge without stealing keyboard focus from active IDE."""
        self._stop_animations()
        self._current_slot = slot
        self._gentle_mode = True
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.jot.show_reminder_banner(slot)
        self.jot.refresh_context()
        hotkey_text = self.jot._fetch_context().get('hotkey', '')
        self.set_hotkey_hint(str(hotkey_text or ''))

        self.setFixedWidth(self.POPUP_WIDTH)
        self.adjustSize()
        area = self._screen_geometry(anchor_pos)
        if anchor_pos is not None:
            x = anchor_pos.x() - self.width() - 12
            if x < area.left() + 12:
                x = area.right() - self.width() - 18
            y = min(max(area.top() + 24, anchor_pos.y() - self.height() // 2), area.bottom() - self.height() - 18)
        else:
            x = area.right() - self.width() - 20
            y = area.bottom() - self.height() - 24
        end_pos = QPoint(x, y)
        start_pos = QPoint(min(area.right() - 24, x + 26), y)
        self.move(start_pos if self._animations_enabled() else end_pos)
        self.show()
        self.raise_()
        self._animate_entrance(start_pos, end_pos, duration_ms=220)

    def _promote_gentle_focus(self) -> None:
        if self._gentle_mode:
            self._remember_previous_foreground_win32()
            self._gentle_mode = False
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
            self._force_foreground_win32()
            self.activateWindow()
            QTimer.singleShot(0, self.jot.focus_input)

    def _on_note_saved_in_popup(self, _result: dict) -> None:
        if self.jot.reminder_bar.isVisible() and callable(self._reminder_action_handler):
            self._reminder_action_handler(self._current_slot, 'done')

    def _animate_hide(self) -> None:
        # 先将焦点交还给唤出前的外部应用，再隐藏浮窗，防止 Windows 自动激活同进程主窗口
        self._restore_previous_foreground_win32()
        if not self._animations_enabled() or not self.isVisible():
            self._stop_animations()
            self.hide()
            self.setWindowOpacity(1.0)
            return
        if self._closing_anim:
            return
        self._stop_animations()
        self._closing_anim = True
        start_pos = self.pos()
        end_pos = QPoint(start_pos.x(), start_pos.y() - 6)
        group = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self, b'windowOpacity', group)
        fade.setDuration(115)
        fade.setStartValue(self.windowOpacity())
        fade.setEndValue(0.0)
        fade.setEasingCurve(QEasingCurve.Type.InCubic)

        glide = QPropertyAnimation(self, b'pos', group)
        glide.setDuration(115)
        glide.setStartValue(start_pos)
        glide.setEndValue(end_pos)
        glide.setEasingCurve(QEasingCurve.Type.InCubic)

        group.addAnimation(fade)
        group.addAnimation(glide)

        def _finish() -> None:
            self._closing_anim = False
            self.hide()
            self.setWindowOpacity(1.0)

        group.finished.connect(_finish)
        self._anim_group = group
        group.start()

    def _on_snooze(self, _minutes: int) -> None:
        if callable(self._reminder_action_handler):
            self._reminder_action_handler(self._current_slot, 'snooze')
        self._animate_hide()

    def _on_mute_today(self) -> None:
        if callable(self._reminder_action_handler):
            self._reminder_action_handler(self._current_slot, 'mute_today')
        self._animate_hide()

    def _on_open_daily(self, date_str: str) -> None:
        self._previous_fg_hwnd = 0
        self._stop_animations()
        self.hide()
        self.setWindowOpacity(1.0)
        if callable(self._open_daily_handler):
            self._open_daily_handler(date_str)

    def dismiss(self) -> None:
        if self.jot.reminder_bar.isVisible() and callable(self._reminder_action_handler):
            self._reminder_action_handler(self._current_slot, 'done')
        self._animate_hide()

    def mousePressEvent(self, event):  # noqa: N802
        self._promote_gentle_focus()
        super().mousePressEvent(event)

    def eventFilter(self, watched, event):
        if watched is self.header:
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._promote_gentle_focus()
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return True
            if event.type() == QEvent.Type.MouseMove and self._drag_offset is not None:
                if event.buttons() & Qt.MouseButton.LeftButton:
                    self.move(event.globalPosition().toPoint() - self._drag_offset)
                    return True
            if event.type() == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
        return super().eventFilter(watched, event)
