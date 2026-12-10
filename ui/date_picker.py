# -*- coding: utf-8 -*-
"""Shared date-edit and calendar presentation for native workbenches."""

from __future__ import annotations

from PyQt6.QtCore import QDate, QPointF, QSize, Qt
from PyQt6.QtGui import QBrush, QColor, QFont, QIcon, QPainter, QPalette, QPen, QPixmap, QTextCharFormat
from PyQt6.QtWidgets import (
    QCalendarWidget,
    QDialog,
    QDialogButtonBox,
    QDateEdit,
    QSpinBox,
    QTableView,
    QToolButton,
    QVBoxLayout,
)


def _calendar_tokens() -> dict[str, str]:
    defaults = {
        'SURFACE': '#FDFDFF',
        'SURFACE_SOFT': '#F2EEFB',
        'TEXT_STRONG': '#262438',
        'TEXT_MUTED': '#615D73',
        'DISABLED_TEXT': '#9C98AC',
        'PRIMARY': '#6C58D9',
        'ON_PRIMARY': '#FFFFFF',
        'DANGER': '#C45371',
    }
    try:
        from ui.theme_manager import ThemeManager
        pal = ThemeManager.instance().palette()
        for key in defaults:
            val = str(pal.get(key) or '').strip()
            if val:
                defaults[key] = val
    except Exception:
        pass
    return defaults


def _chevron_icon(direction: str, color: str, size: int = 14) -> QIcon:
    """Render a crisp vector chevron for calendar prev/next buttons."""
    icon = QIcon()
    for px in (size, size * 2):
        pix = QPixmap(px, px)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(color))
        pen.setWidthF(max(1.8, px * 0.14))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = px * 0.5
        cy = px * 0.5
        dx = px * 0.16
        dy = px * 0.27
        if direction == 'left':
            pts = (QPointF(cx + dx, cy - dy), QPointF(cx - dx, cy), QPointF(cx + dx, cy + dy))
        else:
            pts = (QPointF(cx - dx, cy - dy), QPointF(cx + dx, cy), QPointF(cx - dx, cy + dy))
        painter.drawPolyline(pts)
        painter.end()
        if px > size:
            pix.setDevicePixelRatio(2.0)
        icon.addPixmap(pix)
    return icon


def _apply_calendar_palette(calendar: QCalendarWidget) -> None:
    """Enforce calm light surfaces and readable contrast regardless of parent styles."""
    tok = _calendar_tokens()
    surface = QColor(tok['SURFACE'])
    surface_soft = QColor(tok['SURFACE_SOFT'])
    text_strong = QColor(tok['TEXT_STRONG'])
    text_muted = QColor(tok['TEXT_MUTED'])
    disabled_text = QColor(tok['DISABLED_TEXT'])
    primary = QColor(tok['PRIMARY'])
    on_primary = QColor(tok['ON_PRIMARY'])
    weekend_fg = QColor(tok['DANGER'])

    # 表头（周一~周日）：浅紫底 + 深灰紫粗体，避免刺眼默认纯红
    header_fmt = QTextCharFormat()
    header_fmt.setBackground(QBrush(surface_soft))
    header_fmt.setForeground(QBrush(text_muted))
    header_font = QFont()
    header_font.setWeight(QFont.Weight.DemiBold)
    header_fmt.setFont(header_font)
    calendar.setHeaderTextFormat(header_fmt)

    weekday_fmt = QTextCharFormat()
    weekday_fmt.setForeground(QBrush(text_strong))
    weekday_fmt.setBackground(QBrush(surface))
    for day in (
        Qt.DayOfWeek.Monday,
        Qt.DayOfWeek.Tuesday,
        Qt.DayOfWeek.Wednesday,
        Qt.DayOfWeek.Thursday,
        Qt.DayOfWeek.Friday,
    ):
        calendar.setWeekdayTextFormat(day, weekday_fmt)

    weekend_fmt = QTextCharFormat()
    weekend_fmt.setForeground(QBrush(weekend_fg))
    weekend_fmt.setBackground(QBrush(surface))
    calendar.setWeekdayTextFormat(Qt.DayOfWeek.Saturday, weekend_fmt)
    calendar.setWeekdayTextFormat(Qt.DayOfWeek.Sunday, weekend_fmt)

    # 强制日历日期表格使用不透明浅色画板，避免透明父容器导致日期区发黑
    view = calendar.findChild(QTableView, 'qt_calendar_calendarview')
    if view is not None:
        pal = view.palette()
        for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
            pal.setColor(group, QPalette.ColorRole.Base, surface)
            pal.setColor(group, QPalette.ColorRole.Window, surface)
            pal.setColor(group, QPalette.ColorRole.AlternateBase, surface_soft)
            pal.setColor(group, QPalette.ColorRole.Text, text_strong)
            pal.setColor(group, QPalette.ColorRole.WindowText, text_strong)
            pal.setColor(group, QPalette.ColorRole.Highlight, primary)
            pal.setColor(group, QPalette.ColorRole.HighlightedText, on_primary)
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, surface)
        pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_text)
        view.setPalette(pal)
        view.setAutoFillBackground(True)
        vp = view.viewport()
        if vp is not None:
            vp.setPalette(pal)
            vp.setAutoFillBackground(True)

    # 导航栏左右翻月箭头换成纯白矢量图标，匹配紫色导航底色
    prev_btn = calendar.findChild(QToolButton, 'qt_calendar_prevmonth')
    if prev_btn is not None:
        prev_btn.setIcon(_chevron_icon('left', tok['ON_PRIMARY'], 14))
        prev_btn.setIconSize(QSize(14, 14))
    next_btn = calendar.findChild(QToolButton, 'qt_calendar_nextmonth')
    if next_btn is not None:
        next_btn.setIcon(_chevron_icon('right', tok['ON_PRIMARY'], 14))
        next_btn.setIconSize(QSize(14, 14))

    year_spin = calendar.findChild(QSpinBox, 'qt_calendar_yearedit')
    if year_spin is not None:
        spin_pal = year_spin.palette()
        spin_pal.setColor(QPalette.ColorRole.Base, surface)
        spin_pal.setColor(QPalette.ColorRole.Text, text_strong)
        year_spin.setPalette(spin_pal)


def configure_calendar(calendar: QCalendarWidget, *, object_name: str = 'unified-calendar') -> QCalendarWidget:
    """Apply the common calendar behavior used by every date selector."""
    calendar.setObjectName(object_name)
    calendar.setGridVisible(False)
    calendar.setFirstDayOfWeek(Qt.DayOfWeek.Monday)
    calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
    calendar.setMinimumSize(316, 268)
    _apply_calendar_palette(calendar)
    return calendar


def configure_date_edit(widget: QDateEdit, *, object_name: str | None = None) -> QDateEdit:
    """Configure a native date edit while preserving its caller-owned name."""
    if object_name:
        widget.setObjectName(object_name)
    widget.setCalendarPopup(True)
    configure_calendar(widget.calendarWidget())
    return widget


def choose_date(parent, current: QDate | None = None) -> QDate | None:
    """Open the shared calendar dialog and return the chosen date."""
    dialog = QDialog(parent)
    dialog.setObjectName('unified-date-dialog')
    dialog.setAutoFillBackground(True)
    dialog.setWindowTitle('选择日期')
    dialog.setMinimumSize(356, 352)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(14, 14, 14, 14)
    layout.setSpacing(10)
    calendar = configure_calendar(QCalendarWidget())
    selected = current if current and current.isValid() else QDate.currentDate()
    calendar.setSelectedDate(selected)
    layout.addWidget(calendar, 1)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    from ui.dialog_buttons import localize_button_box
    localize_button_box(buttons, 'zh')
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    calendar.activated.connect(lambda _date: dialog.accept())
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return calendar.selectedDate()


class UnifiedDateEdit(QDateEdit):
    """QDateEdit with the shared calendar behavior installed by default."""

    def __init__(self, date: QDate | None = None, parent=None):
        super().__init__(date or QDate.currentDate(), parent)
        configure_date_edit(self)
