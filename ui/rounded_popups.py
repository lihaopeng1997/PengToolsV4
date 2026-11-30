# -*- coding: utf-8 -*-
"""让菜单与下拉弹层真正圆角。

QMenu / 下拉列表是独立的顶层窗口，QSS 的 border-radius 只画在窗口里面，四角仍露出
方形底色。这里在它们首次 polish（创建原生窗口之前）时打开透明背景、去掉系统方形阴影，
圆角就由 QSS 完整画出来。
"""

from __future__ import annotations

import atexit

from PyQt6.QtCore import QEvent, QObject, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QAbstractItemView, QApplication, QFrame, QMenu, QWidget

from ui.text_actions import localize_native_text_menu

_POPUP_CLASS_NAMES = {'QComboBoxPrivateContainer'}


def _popup_surface_colors() -> tuple[QColor, QColor]:
    try:
        from ui.theme_manager import ThemeManager
        tm = ThemeManager.instance()
        bg = tm.qcolor('ELEVATED_SURFACE')
        border = tm.qcolor('ELEVATED_BORDER')
        if bg.isValid() and bg.alpha() < 255:
            bg.setAlpha(255)
        if not bg.isValid():
            bg = QColor('#FFFFFF')
        if not border.isValid():
            border = QColor('#D0CBDD')
        return bg, border
    except Exception:
        return QColor('#FFFFFF'), QColor('#D0CBDD')


def _prepare_combo_popup_children(container: QWidget) -> None:
    """让内嵌的列表视口透明，由外层圆角容器统一绘制不透明背景，杜绝透底或直角溢出。"""
    for view in container.findChildren(QAbstractItemView):
        view.setFrameShape(QFrame.Shape.NoFrame)
        view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        vp = view.viewport()
        if vp is not None:
            vp.setAutoFillBackground(False)
            vp.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)


class RoundedPopupFilter(QObject):
    def eventFilter(self, watched, event):  # noqa: N802 — Qt API
        etype = event.type()
        if etype == QEvent.Type.Polish and isinstance(watched, QWidget) and watched.isWindow():
            is_combo_popup = watched.metaObject().className() in _POPUP_CLASS_NAMES
            if isinstance(watched, QMenu) or is_combo_popup:
                if not watched.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground):
                    watched.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                    watched.setWindowFlags(
                        watched.windowFlags()
                        | Qt.WindowType.FramelessWindowHint
                        | Qt.WindowType.NoDropShadowWindowHint
                    )
                if isinstance(watched, QFrame):
                    # 下拉容器自带的方框去掉，由 Paint 绘制真实圆角不透明表面
                    watched.setFrameShape(QFrame.Shape.NoFrame)
                    watched.setLineWidth(0)
                if is_combo_popup:
                    _prepare_combo_popup_children(watched)
        elif etype == QEvent.Type.Show and isinstance(watched, QWidget) and watched.isWindow():
            if isinstance(watched, QMenu):
                # Qt creates text menus lazily (including selectable QLabel messages).
                localize_native_text_menu(watched)
            elif watched.metaObject().className() in _POPUP_CLASS_NAMES:
                _prepare_combo_popup_children(watched)
        elif etype == QEvent.Type.Paint and isinstance(watched, QWidget) and watched.isWindow():
            if watched.metaObject().className() in _POPUP_CLASS_NAMES:
                bg, border = _popup_surface_colors()
                painter = QPainter(watched)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                rect = QRectF(watched.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
                painter.setBrush(bg)
                painter.setPen(QPen(border, 1.0))
                painter.drawRoundedRect(rect, 11.0, 11.0)
                painter.end()
                return True
        return False


def install_rounded_popups(app: QApplication | None = None) -> None:
    """为整个应用安装一次（重复调用无副作用）。"""
    app = app or QApplication.instance()
    if app is None or getattr(app, '_rounded_popup_filter', None) is not None:
        return
    popup_filter = RoundedPopupFilter(app)
    app.installEventFilter(popup_filter)
    app._rounded_popup_filter = popup_filter

    # 退出时先摘掉过滤器：解释器收尾阶段 Qt 仍会派发事件，不能再回调 Python
    def _remove():
        try:
            app.removeEventFilter(popup_filter)
        except RuntimeError:
            pass

    app.aboutToQuit.connect(_remove)
    atexit.register(_remove)
