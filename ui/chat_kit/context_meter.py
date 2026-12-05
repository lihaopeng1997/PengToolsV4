# -*- coding: utf-8 -*-
"""Reusable Context Window meter pill & floating breakdown card (Prism calm theme)."""

from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtCore import QPoint, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from tools.agent_core.token_estimator import format_token_count


@dataclass(frozen=True)
class ContextUsageSnapshot:
    """Display-safe breakdown of current model context window usage."""

    instructions_tokens: int = 0
    conversation_tokens: int = 0
    context_window_tokens: int = 128_000
    calibrated: bool = False
    compacted: bool = False
    messages_dropped: int = 0
    window_explicit: bool = False
    status: str = 'ready'

    @property
    def used_tokens(self) -> int:
        return max(0, int(self.instructions_tokens)) + max(0, int(self.conversation_tokens))

    @property
    def free_tokens(self) -> int:
        return max(0, max(1, int(self.context_window_tokens)) - self.used_tokens)

    @property
    def percent_used(self) -> int:
        win = max(1, int(self.context_window_tokens))
        return max(0, min(100, int(round(self.used_tokens * 100.0 / win))))


def _segment_colors(percent: int) -> tuple[QColor, QColor, QColor]:
    """Return (instructions_color, conversation_color, track_color) matching Prism calm palette."""
    if percent >= 92:
        return QColor('#dc2626'), QColor('#f87171'), QColor('#f4f4f5')
    if percent >= 78:
        return QColor('#d97706'), QColor('#fbbf24'), QColor('#f4f4f5')
    return QColor('#52525b'), QColor('#a1a1aa'), QColor('#f4f4f5')


class _DotIndicator(QWidget):
    def __init__(self, fill: QColor, border: QColor | None = None, parent=None):
        super().__init__(parent)
        self._fill = QColor(fill)
        self._border = QColor(border) if border is not None else None
        self.setFixedSize(12, 12)

    def set_colors(self, fill: QColor, border: QColor | None = None) -> None:
        self._fill = QColor(fill)
        self._border = QColor(border) if border is not None else None
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(2.0, 2.0, 8.0, 8.0)
        painter.setBrush(self._fill)
        if self._border is not None:
            painter.setPen(QPen(self._border, 1.0))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(rect)


class _SegmentedContextBar(QWidget):
    """Rounded 3-segment horizontal bar: instructions+tools | conversation | free."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._usage = ContextUsageSnapshot()
        self.setFixedHeight(8)

    def set_usage(self, usage: ContextUsageSnapshot) -> None:
        self._usage = usage
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 1.0:
            return
        radius = h / 2.0
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0.0, 0.0, w, h), radius, radius)
        painter.setClipPath(clip)

        c_instr, c_conv, c_track = _segment_colors(self._usage.percent_used)
        painter.fillRect(QRectF(0.0, 0.0, w, h), c_track)

        win = max(1, int(self._usage.context_window_tokens))
        instr = max(0, int(self._usage.instructions_tokens))
        conv = max(0, int(self._usage.conversation_tokens))
        instr_w = min(w, w * (instr / float(win)))
        if instr > 0 and instr_w < 3.0:
            instr_w = 3.0
        conv_w = min(max(0.0, w - instr_w), w * (conv / float(win)))
        if conv > 0 and conv_w < 3.0 and (w - instr_w) >= 3.0:
            conv_w = 3.0

        if instr_w > 0:
            painter.fillRect(QRectF(0.0, 0.0, instr_w, h), c_instr)
        if conv_w > 0:
            painter.fillRect(QRectF(instr_w, 0.0, conv_w, h), c_conv)


class ContextWindowPopup(QFrame):
    """Floating card displaying detailed context window token breakdown."""

    def __init__(self, parent=None, *, language: str = 'zh'):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._language = language
        self._usage = ContextUsageSnapshot()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)

        self.card = QFrame(self)
        self.card.setObjectName('context-window-card')
        self.card.setFixedWidth(316)
        self.card.setStyleSheet(
            'QFrame#context-window-card {'
            '  background: #ffffff;'
            '  border: 1px solid #e4e4e7;'
            '  border-radius: 12px;'
            '}'
        )
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(15, 23, 42, 34))
        self.card.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        self.title_lbl = QLabel()
        self.title_lbl.setStyleSheet('color: #71717a; font-size: 13px; font-weight: 500;')
        layout.addWidget(self.title_lbl)

        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(8)
        self.percent_lbl = QLabel()
        self.percent_lbl.setStyleSheet('color: #18181b; font-size: 14px; font-weight: 600;')
        self.total_lbl = QLabel()
        self.total_lbl.setStyleSheet('color: #71717a; font-size: 13px;')
        summary_row.addWidget(self.percent_lbl)
        summary_row.addStretch(1)
        summary_row.addWidget(self.total_lbl)
        layout.addLayout(summary_row)

        self.bar = _SegmentedContextBar(self.card)
        layout.addWidget(self.bar)

        rows_box = QVBoxLayout()
        rows_box.setContentsMargins(0, 4, 0, 2)
        rows_box.setSpacing(8)

        self._dot_instr, self._lbl_instr, self._val_instr = self._make_legend_row(
            rows_box, QColor('#52525b'), None,
        )
        self._dot_conv, self._lbl_conv, self._val_conv = self._make_legend_row(
            rows_box, QColor('#a1a1aa'), None,
        )
        self._dot_free, self._lbl_free, self._val_free = self._make_legend_row(
            rows_box, QColor('#f4f4f5'), QColor('#d4d4d8'),
        )
        layout.addLayout(rows_box)

        divider = QFrame(self.card)
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setStyleSheet('color: #f1f2f5; background: #f1f2f5; max-height: 1px;')
        layout.addWidget(divider)

        self.footer_lbl = QLabel()
        self.footer_lbl.setWordWrap(True)
        self.footer_lbl.setStyleSheet('color: #71717a; font-size: 11px;')
        layout.addWidget(self.footer_lbl)

        outer.addWidget(self.card)
        self.set_usage(self._usage)

    def _make_legend_row(self, parent_layout: QVBoxLayout, fill: QColor, border: QColor | None):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        dot = _DotIndicator(fill, border, self.card)
        label = QLabel()
        label.setStyleSheet('color: #18181b; font-size: 13px;')
        value = QLabel()
        value.setStyleSheet('color: #18181b; font-size: 13px; font-weight: 500;')
        row.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(label, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        row.addWidget(value, 0, Qt.AlignmentFlag.AlignVCenter)
        parent_layout.addLayout(row)
        return dot, label, value

    def set_language(self, language: str) -> None:
        self._language = language
        self.set_usage(self._usage)

    def set_usage(self, usage: ContextUsageSnapshot) -> None:
        self._usage = usage
        zh = self._language == 'zh'
        pct = usage.percent_used
        used_str = format_token_count(usage.used_tokens)
        win_str = format_token_count(usage.context_window_tokens, exact_round=True)

        c_instr, c_conv, c_track = _segment_colors(pct)
        self._dot_instr.set_colors(c_instr, None)
        self._dot_conv.set_colors(c_conv, None)
        self._dot_free.set_colors(c_track, QColor('#d4d4d8'))

        self.title_lbl.setText('上下文窗口' if zh else 'Context window')
        self.percent_lbl.setText(f'{pct}% used')
        self.total_lbl.setText(f'{used_str} of {win_str} tokens')
        self.bar.set_usage(usage)

        self._lbl_instr.setText('Instructions and tools' if not zh else '系统指令与工具')
        self._val_instr.setText(format_token_count(usage.instructions_tokens))
        self._lbl_conv.setText('对话' if zh else 'Conversation')
        self._val_conv.setText(format_token_count(usage.conversation_tokens))
        self._lbl_free.setText('剩余可用' if zh else 'Free')
        self._val_free.setText(format_token_count(usage.free_tokens))

        notes: list[str] = []
        if usage.calibrated:
            notes.append('已按网关实测 prompt_tokens 校准' if zh else 'Calibrated with gateway prompt_tokens')
        else:
            notes.append('本地 token 估算（可在设置→模型调整窗口）' if zh else 'Local token estimate (configure window in Settings)')
        if usage.compacted:
            if usage.messages_dropped > 0:
                notes.append(
                    f'已自动压缩（本轮省略 {usage.messages_dropped} 条旧消息，原文保留）'
                    if zh else
                    f'Auto-compacted ({usage.messages_dropped} older messages omitted; history kept)'
                )
            else:
                notes.append('已自动压缩 · 原文保留' if zh else 'Auto-compacted · history kept')
        self.footer_lbl.setText(' · '.join(notes))
        self.adjustSize()


class ContextWindowPillButton(QPushButton):
    """Compact composer pill with circular progress ring; click opens ContextWindowPopup."""

    def __init__(self, parent=None, *, language: str = 'zh'):
        super().__init__(parent)
        self._language = language
        self._usage = ContextUsageSnapshot()
        self._popup: ContextWindowPopup | None = None
        self.setObjectName('chat-context-pill')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(26)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(
            'QPushButton#chat-context-pill {'
            '  background: transparent;'
            '  border: 1px solid #e4e4e7;'
            '  border-radius: 13px;'
            '  padding: 0 9px 0 24px;'
            '  color: #52525b;'
            '  font-size: 12px;'
            '  font-weight: 500;'
            '}'
            'QPushButton#chat-context-pill:hover {'
            '  background: #f4f4f5;'
            '  border-color: #d4d4d8;'
            '  color: #18181b;'
            '}'
        )
        self.clicked.connect(self.toggle_popup)
        self.set_usage(self._usage)

    @property
    def usage(self) -> ContextUsageSnapshot:
        return self._usage

    def set_language(self, language: str) -> None:
        self._language = language
        if self._popup is not None:
            self._popup.set_language(language)
        self.set_usage(self._usage)

    def set_usage(self, usage: ContextUsageSnapshot) -> None:
        self._usage = usage
        pct = usage.percent_used
        used_str = format_token_count(usage.used_tokens)
        win_str = format_token_count(usage.context_window_tokens, exact_round=True)
        zh = self._language == 'zh'
        self.setText(f'{pct}%')
        self.setToolTip(
            f'上下文窗口：{pct}%（{used_str} / {win_str} tokens）· 点击查看详情'
            if zh else
            f'Context window: {pct}% ({used_str} / {win_str} tokens) · Click for details'
        )
        self.setAccessibleName(self.toolTip())
        if self._popup is not None:
            self._popup.set_usage(usage)
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        base = super().sizeHint()
        return QSize(max(62, base.width()), 26)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(7.0, (self.height() - 12.0) / 2.0, 12.0, 12.0)
        c_main, _c_conv, _c_track = _segment_colors(self._usage.percent_used)
        painter.setPen(QPen(QColor('#e4e4e7'), 2.0))
        painter.drawEllipse(rect)
        span = int(-round(360.0 * 16.0 * (self._usage.percent_used / 100.0)))
        if span != 0:
            pen = QPen(c_main, 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(rect, 90 * 16, span)

    def _ensure_popup(self) -> ContextWindowPopup:
        if self._popup is None:
            self._popup = ContextWindowPopup(self.window(), language=self._language)
            self._popup.set_usage(self._usage)
        return self._popup

    def toggle_popup(self) -> None:
        popup = self._ensure_popup()
        if popup.isVisible():
            popup.hide()
            return
        popup.set_usage(self._usage)
        popup.adjustSize()
        anchor = self.mapToGlobal(QPoint(0, 0))
        x = anchor.x()
        y = anchor.y() - popup.height() - 4
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = max(avail.left() + 4, min(x, avail.right() - popup.width() - 4))
            if y < avail.top() + 4:
                y = anchor.y() + self.height() + 4
        popup.move(x, y)
        popup.show()


__all__ = [
    'ContextUsageSnapshot',
    'ContextWindowPillButton',
    'ContextWindowPopup',
]
