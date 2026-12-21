# -*- coding: utf-8 -*-
"""通用编辑器 / 树 / 表格字体缩放控制器（支持 Ctrl+滚轮、Ctrl+±/0 与紧凑按钮条）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from PyQt6.QtCore import QEvent, QObject, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QTableWidget,
    QTextEdit,
    QTreeView,
    QTreeWidget,
    QWidget,
)

from ui.design_system import apply_button, mono_font


MIN_ZOOM_DELTA = -3
MAX_ZOOM_DELTA = 16
_MONO_CSS_FAMILY = "'Cascadia Mono', 'Consolas', 'JetBrains Mono', 'Courier New', monospace"


def base_ui_font_px() -> int:
    """读取当前全局界面字号基准（px）；默认 12px。"""
    app = QApplication.instance()
    if app is not None:
        raw = app.property('ui_font_size')
        try:
            val = int(raw)
            if 9 <= val <= 20:
                return val
        except (TypeError, ValueError):
            pass
    return 12


def zoom_target_px(delta: int) -> int:
    """将缩放步长偏移转换为受限像素字号（9px ~ 30px）。"""
    return max(9, min(30, base_ui_font_px() + int(delta)))


def zoom_percent_text(delta: int) -> str:
    """返回当前缩放比例文本（delta=0 时恒为 100%）。"""
    if int(delta) == 0:
        return '100%'
    base = max(1, base_ui_font_px())
    return f'{round(zoom_target_px(delta) * 100 / base)}%'


@dataclass
class _ZoomTarget:
    widget: QWidget
    kind: str  # 'text' | 'tree' | 'table'
    mono: bool
    orig_font: QFont
    orig_doc_font: Optional[QFont]
    orig_row_height: int
    viewport: Optional[QWidget]


class FontZoomGroup(QObject):
    """在多个页签之间同步缩放档位（如格式工具内 JSON / XML / SQL / 对比页签）。"""

    delta_changed = pyqtSignal(int)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._delta = 0
        self._controllers: list['FontZoomController'] = []

    def delta(self) -> int:
        return self._delta

    def attach(self, controller: 'FontZoomController') -> None:
        if controller in self._controllers:
            return
        self._controllers.append(controller)
        controller.destroyed.connect(lambda *_: self._detach(controller))
        if controller.delta() != self._delta:
            controller.set_delta(self._delta, propagate_group=False)

    def _detach(self, controller: 'FontZoomController') -> None:
        try:
            self._controllers.remove(controller)
        except ValueError:
            pass

    def broadcast(self, delta: int, *, sender: Optional['FontZoomController'] = None) -> None:
        clamped = max(MIN_ZOOM_DELTA, min(MAX_ZOOM_DELTA, int(delta)))
        if clamped == self._delta:
            return
        self._delta = clamped
        alive: list['FontZoomController'] = []
        for ctrl in list(self._controllers):
            try:
                if ctrl is not sender:
                    ctrl.set_delta(clamped, propagate_group=False)
                alive.append(ctrl)
            except RuntimeError:
                pass
        self._controllers = alive
        self.delta_changed.emit(clamped)


class FontZoomController(QObject):
    """为一组编辑器/树/表格提供 Ctrl+滚轮、Ctrl+±/0 与工具栏按钮缩放。"""

    delta_changed = pyqtSignal(int)

    def __init__(
        self,
        host: QWidget,
        *,
        group: Optional[FontZoomGroup] = None,
        language: str = 'zh',
    ):
        super().__init__(host)
        self._host = host
        self._group = group
        self._language = language
        self._delta = 0
        self._wheel_accum = 0
        self._targets: list[_ZoomTarget] = []
        self._bars: list[tuple[QPushButton, QPushButton, QPushButton]] = []
        self._shortcuts: list[QShortcut] = []
        self._install_shortcuts()
        if group is not None:
            group.attach(self)

    def _install_shortcuts(self) -> None:
        for seq, slot in (
            ('Ctrl+=', self.zoom_in),
            ('Ctrl++', self.zoom_in),
            ('Ctrl+-', self.zoom_out),
            ('Ctrl+0', self.reset),
        ):
            sc = QShortcut(QKeySequence(seq), self._host)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(slot)
            self._shortcuts.append(sc)

    def delta(self) -> int:
        return self._delta

    def current_px(self) -> int:
        return zoom_target_px(self._delta)

    def current_mono_font(self) -> QFont:
        """返回与当前缩放档位一致的等宽字体（供动态填表单元格复用）。"""
        font = mono_font()
        if self._delta != 0:
            font.setPixelSize(self.current_px())
        return font

    def set_group(self, group: Optional[FontZoomGroup]) -> None:
        if group is self._group:
            return
        self._group = group
        if group is not None:
            group.attach(self)

    def register(self, widget: QWidget, *, mono: Optional[bool] = None) -> None:
        if widget is None:
            return
        for existing in self._targets:
            if existing.widget is widget:
                return
        if isinstance(widget, (QPlainTextEdit, QTextEdit)):
            kind = 'text'
            use_mono = True if mono is None else bool(mono)
            orig_doc_font = QFont(widget.document().defaultFont())
            orig_row_h = 0
        elif isinstance(widget, (QTreeWidget, QTreeView)):
            kind = 'tree'
            use_mono = False if mono is None else bool(mono)
            orig_doc_font = None
            orig_row_h = 0
        elif isinstance(widget, (QTableWidget, QTableView)):
            kind = 'table'
            use_mono = False if mono is None else bool(mono)
            orig_doc_font = None
            orig_row_h = max(24, int(widget.verticalHeader().defaultSectionSize()))
        else:
            return

        viewport = widget.viewport() if isinstance(widget, QAbstractScrollArea) else None
        entry = _ZoomTarget(
            widget=widget,
            kind=kind,
            mono=use_mono,
            orig_font=QFont(widget.font()),
            orig_doc_font=orig_doc_font,
            orig_row_height=orig_row_h,
            viewport=viewport,
        )
        self._targets.append(entry)

        if viewport is not None:
            viewport.installEventFilter(self)
        else:
            widget.installEventFilter(self)

        if hasattr(widget, 'zoom_requested'):
            try:
                setattr(widget, '_has_external_zoom_handler', True)
                widget.zoom_requested.connect(self.step)
            except Exception:
                pass

        widget.destroyed.connect(lambda *_: self._unregister(widget))
        if self._delta != 0:
            self._apply_to_target(entry)

    def _unregister(self, widget: QWidget) -> None:
        self._targets = [item for item in self._targets if item.widget is not widget]

    def build_toolbar_widget(self, parent: Optional[QWidget] = None) -> QWidget:
        """构建紧凑缩放按钮组（A- / 100% / A+），与 Prism 28px 工具栏齐平。"""
        host = QWidget(parent or self._host)
        host.setObjectName('font-zoom-bar')
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)

        minus_btn = QPushButton('A-')
        apply_button(minus_btn, 'ghost', compact=True)
        minus_btn.clicked.connect(self.zoom_out)
        row.addWidget(minus_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        reset_btn = QPushButton('100%')
        apply_button(reset_btn, 'ghost', compact=True)
        reset_btn.setMinimumWidth(52)
        reset_btn.clicked.connect(self.reset)
        row.addWidget(reset_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        plus_btn = QPushButton('A+')
        apply_button(plus_btn, 'ghost', compact=True)
        plus_btn.clicked.connect(self.zoom_in)
        row.addWidget(plus_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        bar = (minus_btn, reset_btn, plus_btn)
        self._bars.append(bar)
        host.destroyed.connect(lambda *_: self._remove_bar(bar))
        self._sync_bars()
        return host

    def _remove_bar(self, bar: tuple[QPushButton, QPushButton, QPushButton]) -> None:
        try:
            self._bars.remove(bar)
        except ValueError:
            pass

    def set_language(self, language: str) -> None:
        self._language = language
        self._sync_bars()

    def zoom_in(self) -> None:
        self.step(1)

    def zoom_out(self) -> None:
        self.step(-1)

    def reset(self) -> None:
        self.set_delta(0)

    def step(self, steps: int) -> None:
        if not steps:
            return
        self.set_delta(self._delta + int(steps))

    def set_delta(self, delta: int, *, propagate_group: bool = True) -> None:
        clamped = max(MIN_ZOOM_DELTA, min(MAX_ZOOM_DELTA, int(delta)))
        if clamped == self._delta:
            self._sync_bars()
            return
        self._delta = clamped
        self._apply_all()
        self._sync_bars()
        if propagate_group and self._group is not None:
            self._group.broadcast(clamped, sender=self)
        self.delta_changed.emit(clamped)

    def _sync_bars(self) -> None:
        zh = self._language == 'zh'
        pct = zoom_percent_text(self._delta)
        px = self.current_px()
        can_out = self._delta > MIN_ZOOM_DELTA
        can_in = self._delta < MAX_ZOOM_DELTA
        tip_out = '缩小字体（Ctrl+- 或 Ctrl+向下滚轮）' if zh else 'Zoom out (Ctrl+- or Ctrl+Wheel Down)'
        tip_in = '放大字体（Ctrl++ 或 Ctrl+向上滚轮）' if zh else 'Zoom in (Ctrl++ or Ctrl+Wheel Up)'
        tip_reset = (
            f'当前字体 {pct}（{px}px），点击或按 Ctrl+0 还原默认，支持 Ctrl+滚轮'
            if zh else
            f'Current zoom {pct} ({px}px). Click or press Ctrl+0 to reset; Ctrl+Wheel supported.'
        )
        alive: list[tuple[QPushButton, QPushButton, QPushButton]] = []
        for minus_btn, reset_btn, plus_btn in self._bars:
            try:
                minus_btn.setEnabled(can_out)
                minus_btn.setToolTip(tip_out)
                reset_btn.setText(pct)
                reset_btn.setToolTip(tip_reset)
                plus_btn.setEnabled(can_in)
                plus_btn.setToolTip(tip_in)
                alive.append((minus_btn, reset_btn, plus_btn))
            except RuntimeError:
                pass
        self._bars = alive

    def _apply_all(self) -> None:
        alive: list[_ZoomTarget] = []
        for entry in list(self._targets):
            if self._apply_to_target(entry):
                alive.append(entry)
        self._targets = alive

    def _apply_to_target(self, entry: _ZoomTarget) -> bool:
        widget = entry.widget
        try:
            obj_name = widget.objectName().strip()
        except RuntimeError:
            return False

        delta = self._delta
        px = self.current_px()

        try:
            if entry.kind == 'text':
                cls = 'QPlainTextEdit' if isinstance(widget, QPlainTextEdit) else 'QTextEdit'
                sel = f'{cls}#{obj_name}' if obj_name else cls
                if delta == 0:
                    widget.setStyleSheet('')
                    widget.setFont(entry.orig_font)
                    if entry.orig_doc_font is not None:
                        widget.document().setDefaultFont(entry.orig_doc_font)
                else:
                    fam = f'font-family: {_MONO_CSS_FAMILY}; ' if entry.mono else ''
                    widget.setStyleSheet(f'{sel} {{ {fam}font-size: {px}px; }}')
                    font = QFont(entry.orig_font)
                    font.setPixelSize(px)
                    widget.setFont(font)
                    widget.document().setDefaultFont(font)
                if hasattr(widget, 'on_font_zoom_changed'):
                    widget.on_font_zoom_changed()
                widget.viewport().update()
            elif entry.kind == 'tree':
                cls = 'QTreeWidget' if isinstance(widget, QTreeWidget) else 'QTreeView'
                sel = f'{cls}#{obj_name}' if obj_name else cls
                if delta == 0:
                    widget.setStyleSheet('')
                    widget.setFont(entry.orig_font)
                else:
                    item_h = max(24, px + 14)
                    widget.setStyleSheet(
                        f'{sel}, {sel}::item {{ font-size: {px}px; }} '
                        f'{sel}::item {{ min-height: {item_h}px; }}'
                    )
                    font = QFont(entry.orig_font)
                    font.setPixelSize(px)
                    widget.setFont(font)
                widget.doItemsLayout()
                widget.updateGeometries()
                widget.viewport().update()
            elif entry.kind == 'table':
                cls = 'QTableWidget' if isinstance(widget, QTableWidget) else 'QTableView'
                sel = f'{cls}#{obj_name}' if obj_name else cls
                if delta == 0:
                    widget.setStyleSheet('')
                    widget.setFont(entry.orig_font)
                    widget.verticalHeader().setDefaultSectionSize(entry.orig_row_height)
                else:
                    widget.setStyleSheet(f'{sel}, {sel}::item {{ font-size: {px}px; }}')
                    font = QFont(entry.orig_font)
                    font.setPixelSize(px)
                    widget.setFont(font)
                    widget.verticalHeader().setDefaultSectionSize(max(entry.orig_row_height, px + 14))
                if isinstance(widget, QTableWidget):
                    self._sync_table_widget_item_fonts(widget, delta=delta, px=px)
                widget.updateGeometries()
                widget.viewport().update()
        except RuntimeError:
            return False
        return True

    @staticmethod
    def _sync_table_widget_item_fonts(table: QTableWidget, *, delta: int, px: int) -> None:
        rows = table.rowCount()
        cols = table.columnCount()
        if rows <= 0 or cols <= 0:
            return
        base_mono = mono_font()
        for r in range(rows):
            for c in range(cols):
                item = table.item(r, c)
                if item is None:
                    continue
                raw_font = item.data(Qt.ItemDataRole.FontRole)
                if not isinstance(raw_font, QFont):
                    continue
                updated = QFont(raw_font)
                if delta == 0:
                    if updated.fixedPitch():
                        updated.setPointSize(base_mono.pointSize())
                    else:
                        updated.setPixelSize(base_ui_font_px())
                else:
                    updated.setPixelSize(px)
                item.setFont(updated)

    def eventFilter(self, watched, event):  # noqa: N802 — Qt API
        if event.type() == QEvent.Type.Wheel and bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            angle_y = event.angleDelta().y()
            if angle_y != 0:
                if (self._wheel_accum > 0 and angle_y < 0) or (self._wheel_accum < 0 and angle_y > 0):
                    self._wheel_accum = 0
                self._wheel_accum += angle_y
                step_unit = 120
                steps = 0
                while abs(self._wheel_accum) >= step_unit:
                    if self._wheel_accum > 0:
                        steps += 1
                        self._wheel_accum -= step_unit
                    else:
                        steps -= 1
                        self._wheel_accum += step_unit
                if steps == 0 and abs(self._wheel_accum) >= 60:
                    steps = 1 if self._wheel_accum > 0 else -1
                    self._wheel_accum = 0
                if steps:
                    self.step(steps)
                event.accept()
                return True
            pixel_y = event.pixelDelta().y()
            if pixel_y != 0:
                self.step(1 if pixel_y > 0 else -1)
                event.accept()
                return True
        return super().eventFilter(watched, event)
