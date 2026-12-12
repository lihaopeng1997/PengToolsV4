# -*- coding: utf-8 -*-
"""Rich image/file attachment preview strips and full-resolution image lightbox for Chat & Agent."""

from __future__ import annotations

import base64
from datetime import datetime
import os
import uuid

from PyQt6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QIODevice,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QDesktopServices,
    QFontMetrics,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry
from ui.file_icons import file_type_icon


def resolve_attachment_path(att: dict, *, workspace_dir: str = '') -> str:
    """Resolve an attachment's local filesystem path from path or workspace-relative rel."""
    raw = str(att.get('path') or '').strip()
    if raw and os.path.isfile(raw):
        return raw
    rel = str(att.get('rel') or '').strip()
    if rel and workspace_dir:
        candidate = os.path.normpath(os.path.join(workspace_dir, rel))
        if os.path.isfile(candidate):
            return candidate
    return raw


def load_attachment_pixmap(att: dict, *, workspace_dir: str = '') -> QPixmap:
    """Load a QPixmap from an attachment's in-memory data_uri or local file path."""
    data_uri = str(att.get('data_uri') or '').strip()
    if data_uri.startswith('data:') and ',' in data_uri:
        try:
            b64_part = data_uri.split(',', 1)[1]
            raw_bytes = base64.b64decode(b64_part)
            pix = QPixmap()
            if pix.loadFromData(raw_bytes) and not pix.isNull():
                return pix
        except Exception:
            pass
    path = resolve_attachment_path(att, workspace_dir=workspace_dir)
    if path and os.path.isfile(path):
        pix = QPixmap(path)
        if not pix.isNull():
            return pix
    return QPixmap()


def _rounded_thumbnail(pix: QPixmap, target_w: int, target_h: int, *, radius: float = 8.0, cover: bool = True) -> QPixmap:
    """Create a crisp HiDPI rounded thumbnail (cover crop or fit)."""
    if pix.isNull() or target_w <= 0 or target_h <= 0:
        return QPixmap()
    scale = 2
    pw = target_w * scale
    ph = target_h * scale
    if cover:
        scaled = pix.scaled(
            pw, ph,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = max(0, (scaled.width() - pw) // 2)
        y = max(0, (scaled.height() - ph) // 2)
        cropped = scaled.copy(x, y, pw, ph)
    else:
        cropped = pix.scaled(
            pw, ph,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pw, ph = cropped.width(), cropped.height()

    out = QPixmap(pw, ph)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0.0, 0.0, float(pw), float(ph)), radius * scale, radius * scale)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    out.setDevicePixelRatio(float(scale))
    return out


def _format_bytes(size: int) -> str:
    n = max(0, int(size or 0))
    if n <= 0:
        return ''
    if n >= 1024 * 1024:
        return f'{n / (1024 * 1024):.1f} MB'
    if n >= 1024:
        return f'{n / 1024:.0f} KB'
    return f'{n} B'


class ImageLightboxDialog(QDialog):
    """Zoomable image viewer dialog for inspecting chat/agent attached images."""

    def __init__(
        self,
        pixmap: QPixmap,
        *,
        name: str = '图片预览',
        file_path: str = '',
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName('image-lightbox-dialog')
        self.setWindowTitle(name or '图片预览')
        self._source = pixmap
        self._file_path = str(file_path or '').strip()
        self._zoom = 1.0
        self._fit_mode = True
        clamp_dialog_geometry(self, 900, 660, min_width=520, min_height=400)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        # Header toolbar
        bar = QHBoxLayout()
        bar.setContentsMargins(2, 0, 2, 0)
        bar.setSpacing(8)

        title_lbl = QLabel(name or '图片预览', self)
        title_lbl.setObjectName('confirm-title')
        title_lbl.setMinimumWidth(0)
        bar.addWidget(title_lbl, 1)

        meta_parts = [f'{pixmap.width()} × {pixmap.height()}']
        if self._file_path and os.path.isfile(self._file_path):
            try:
                sz = _format_bytes(os.path.getsize(self._file_path))
                if sz:
                    meta_parts.append(sz)
            except OSError:
                pass
        meta_lbl = QLabel(' · '.join(meta_parts), self)
        meta_lbl.setObjectName('field-hint')
        bar.addWidget(meta_lbl, 0)

        self.zoom_out_btn = QPushButton('－', self)
        apply_button(self.zoom_out_btn, 'secondary', compact=True)
        self.zoom_out_btn.setProperty('iconSquare', True)
        self.zoom_out_btn.setFixedWidth(30)
        self.zoom_out_btn.setToolTip('缩小')
        self.zoom_out_btn.clicked.connect(lambda: self._step_zoom(0.8))
        bar.addWidget(self.zoom_out_btn, 0)

        self.zoom_pct_label = QLabel('100%', self)
        self.zoom_pct_label.setObjectName('field-hint')
        self.zoom_pct_label.setMinimumWidth(46)
        self.zoom_pct_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bar.addWidget(self.zoom_pct_label, 0)

        self.zoom_in_btn = QPushButton('＋', self)
        apply_button(self.zoom_in_btn, 'secondary', compact=True)
        self.zoom_in_btn.setProperty('iconSquare', True)
        self.zoom_in_btn.setFixedWidth(30)
        self.zoom_in_btn.setToolTip('放大')
        self.zoom_in_btn.clicked.connect(lambda: self._step_zoom(1.25))
        bar.addWidget(self.zoom_in_btn, 0)

        self.fit_btn = QPushButton('适应窗口', self)
        apply_button(self.fit_btn, 'secondary', compact=True)
        self.fit_btn.clicked.connect(self._fit_to_window)
        bar.addWidget(self.fit_btn, 0)

        self.actual_btn = QPushButton('100%', self)
        apply_button(self.actual_btn, 'secondary', compact=True)
        self.actual_btn.clicked.connect(lambda: self._set_zoom(1.0))
        bar.addWidget(self.actual_btn, 0)

        self.copy_btn = QPushButton('复制图片', self)
        apply_button(self.copy_btn, 'secondary', compact=True)
        self.copy_btn.clicked.connect(self._copy_image)
        bar.addWidget(self.copy_btn, 0)

        if self._file_path and os.path.isfile(self._file_path):
            self.open_sys_btn = QPushButton('系统打开', self)
            apply_button(self.open_sys_btn, 'secondary', compact=True)
            self.open_sys_btn.clicked.connect(self._open_system)
            bar.addWidget(self.open_sys_btn, 0)

        root.addLayout(bar)

        # Scrollable dark-slate canvas so both light screenshots and transparent PNGs read crisply
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName('image-lightbox-scroll')
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidgetResizable(False)
        self.scroll.setStyleSheet(
            'QScrollArea#image-lightbox-scroll {'
            '  background: #1B1A26;'
            '  border: 1px solid #DFD9F0;'
            '  border-radius: 10px;'
            '}'
        )
        self.image_label = QLabel(self.scroll)
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setStyleSheet('background: transparent;')
        self.image_label.installEventFilter(self)
        self.scroll.setWidget(self.image_label)
        self.scroll.viewport().installEventFilter(self)
        root.addWidget(self.scroll, 1)

        hint = QLabel('提示：Ctrl + 滚轮缩放，双击切换「适应窗口 / 100%」，按 Esc 关闭', self)
        hint.setObjectName('field-hint')
        root.addWidget(hint, 0)

        QTimer.singleShot(0, self._fit_to_window)

    def _render_scaled(self) -> None:
        if self._source.isNull():
            return
        w = max(24, int(round(self._source.width() * self._zoom)))
        h = max(24, int(round(self._source.height() * self._zoom)))
        scaled = self._source.scaled(
            w, h,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.image_label.setPixmap(scaled)
        self.image_label.resize(scaled.size())
        self.zoom_pct_label.setText(f'{int(round(self._zoom * 100))}%')

    def _fit_to_window(self) -> None:
        if self._source.isNull():
            return
        self._fit_mode = True
        vp = self.scroll.viewport().size()
        avail_w = max(120, vp.width() - 24)
        avail_h = max(120, vp.height() - 24)
        ratio = min(1.0, avail_w / max(1, self._source.width()), avail_h / max(1, self._source.height()))
        self._zoom = max(0.1, min(4.0, ratio))
        self._render_scaled()

    def _set_zoom(self, value: float) -> None:
        self._fit_mode = False
        self._zoom = max(0.15, min(5.0, float(value)))
        self._render_scaled()

    def _step_zoom(self, factor: float) -> None:
        self._set_zoom(self._zoom * factor)

    def _copy_image(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None and not self._source.isNull():
            cb.setPixmap(self._source)
            self.copy_btn.setText('已复制')
            QTimer.singleShot(1400, lambda: self.copy_btn.setText('复制图片'))

    def _open_system(self) -> None:
        if self._file_path and os.path.isfile(self._file_path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._file_path))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._fit_mode:
            self._fit_to_window()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched in (self.image_label, self.scroll.viewport()):
            if event.type() == QEvent.Type.MouseButtonDblClick:
                if self._fit_mode:
                    self._set_zoom(1.0)
                else:
                    self._fit_to_window()
                return True
            if event.type() == QEvent.Type.Wheel and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                delta = event.angleDelta().y()
                if delta > 0:
                    self._step_zoom(1.15)
                elif delta < 0:
                    self._step_zoom(0.87)
                return True
        return super().eventFilter(watched, event)


def open_attachment_preview(parent: QWidget | None, att: dict, *, workspace_dir: str = '') -> bool:
    """Open an image attachment in ImageLightboxDialog, or open a local file attachment."""
    kind = str(att.get('kind') or 'file').strip().lower()
    name = str(att.get('name') or os.path.basename(str(att.get('path') or att.get('rel') or '')) or '附件')
    path = resolve_attachment_path(att, workspace_dir=workspace_dir)
    if kind == 'image':
        pix = load_attachment_pixmap(att, workspace_dir=workspace_dir)
        if not pix.isNull():
            dlg = ImageLightboxDialog(pix, name=name, file_path=path, parent=parent)
            dlg.exec()
            dlg.deleteLater()
            return True
        from ui.confirm_dialog import show_warning
        show_warning(
            parent,
            '无法查看图片',
            f'图片「{name}」已移动或删除，且当前会话无缓存副本。',
        )
        return False
    if path and os.path.isfile(path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        return True
    from ui.confirm_dialog import show_warning
    show_warning(parent, '无法打开文件', f'找不到本地文件：{path or name}')
    return False


class _ClickableThumbCard(QFrame):
    """Clickable rounded thumbnail card (for composer preview or sent user message)."""

    clicked = pyqtSignal()
    remove_clicked = pyqtSignal()

    def __init__(
        self,
        att: dict,
        *,
        workspace_dir: str = '',
        thumb_w: int = 136,
        thumb_h: int = 96,
        removable: bool = False,
        on_dark_bubble: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._att = dict(att)
        self._removable = bool(removable)
        name = str(att.get('name') or os.path.basename(str(att.get('path') or att.get('rel') or '')) or 'image')
        self.setObjectName('chat-img-thumb-card')
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        pix = load_attachment_pixmap(att, workspace_dir=workspace_dir)
        self._has_pixmap = not pix.isNull()

        if self._has_pixmap:
            if removable:
                # Square cover thumbnail for compact composer strip
                box_w, box_h = thumb_w, thumb_h
                thumb = _rounded_thumbnail(pix, box_w, box_h, radius=8.0, cover=True)
            else:
                # Aspect-preserving fit thumbnail inside user bubble
                scaled = pix.scaled(
                    thumb_w, thumb_h,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                box_w = max(56, scaled.width())
                box_h = max(44, scaled.height())
                thumb = _rounded_thumbnail(pix, box_w, box_h, radius=8.0, cover=False)

            self.setFixedSize(box_w + 4, box_h + 4)
            border_color = 'rgba(255, 255, 255, 110)' if on_dark_bubble else '#D8D1EE'
            self.setStyleSheet(
                f'QFrame#chat-img-thumb-card {{'
                f'  background: rgba(255, 255, 255, 26);'
                f'  border: 1px solid {border_color};'
                f'  border-radius: 10px;'
                f'}}'
                f'QFrame#chat-img-thumb-card:hover {{'
                f'  border-color: #FFFFFF;'
                f'}}'
            )
            lay = QVBoxLayout(self)
            lay.setContentsMargins(2, 2, 2, 2)
            lay.setSpacing(0)
            img_lbl = QLabel(self)
            img_lbl.setPixmap(thumb)
            img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            img_lbl.setStyleSheet('background: transparent; border: none;')
            lay.addWidget(img_lbl)

            # Bottom subtle filename caption pill inside message thumbnails
            if not removable:
                cap = QLabel(self)
                fm = QFontMetrics(cap.font())
                short = fm.elidedText(name, Qt.TextElideMode.ElideMiddle, max(44, box_w - 14))
                cap.setText(short)
                cap.setStyleSheet(
                    'QLabel {'
                    '  background: rgba(24, 22, 38, 168);'
                    '  color: #FFFFFF;'
                    '  border-radius: 5px;'
                    '  padding: 1px 5px;'
                    '  font-size: 10px;'
                    '}'
                )
                cap.adjustSize()
                cap.move(5, max(4, box_h - cap.height() - 2))
                cap.raise_()
        else:
            # Graceful fallback when original file was deleted/moved
            self.setFixedHeight(32)
            bg = 'rgba(255, 255, 255, 36)' if on_dark_bubble else '#F3F0FA'
            fg = '#FFFFFF' if on_dark_bubble else '#4E4968'
            bd = 'rgba(255, 255, 255, 85)' if on_dark_bubble else '#DCD5F0'
            self.setStyleSheet(
                f'QFrame#chat-img-thumb-card {{'
                f'  background: {bg}; border: 1px solid {bd}; border-radius: 8px;'
                f'}}'
            )
            lay = QHBoxLayout(self)
            lay.setContentsMargins(8, 4, 8, 4)
            lay.setSpacing(6)
            ico = QLabel(self)
            ico.setPixmap(file_type_icon(name, is_dir=False).pixmap(QSize(16, 16)))
            ico.setStyleSheet('background: transparent; border: none;')
            txt = QLabel(name, self)
            txt.setStyleSheet(f'color: {fg}; font-size: 12px; background: transparent; border: none;')
            lay.addWidget(ico, 0)
            lay.addWidget(txt, 0)

        tip_parts = [name]
        if self._has_pixmap:
            tip_parts.append(f'{pix.width()}×{pix.height()}')
            tip_parts.append('点击查看大图')
        else:
            tip_parts.append('原图片文件已不可用')
        if att.get('est_tokens'):
            tip_parts.append(f'约 {int(att["est_tokens"])} tokens')
        self.setToolTip(' · '.join(tip_parts))

        if removable:
            rm = QToolButton(self)
            rm.setText('×')
            rm.setFixedSize(18, 18)
            rm.setCursor(Qt.CursorShape.PointingHandCursor)
            rm.setToolTip('移除附件')
            rm.setStyleSheet(
                'QToolButton {'
                '  background: rgba(38, 36, 56, 200); color: #FFFFFF;'
                '  border: none; border-radius: 9px; font-size: 12px; font-weight: 700; padding: 0px;'
                '}'
                'QToolButton:hover { background: #DC2626; }'
            )
            rm.move(max(2, self.width() - 20), 2)
            rm.clicked.connect(self.remove_clicked.emit)
            rm.raise_()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _ClickableFileChip(QFrame):
    """Compact file attachment chip with crisp file-type icon and optional token badge & remove button."""

    clicked = pyqtSignal()
    remove_clicked = pyqtSignal()

    def __init__(
        self,
        att: dict,
        *,
        removable: bool = False,
        on_dark_bubble: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName('chat-file-chip')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(30)
        name = str(att.get('name') or os.path.basename(str(att.get('rel') or att.get('path') or '')) or '文件')
        badge = str(att.get('badge') or '').strip()

        if on_dark_bubble:
            bg, bd, fg, muted = 'rgba(255, 255, 255, 34)', 'rgba(255, 255, 255, 92)', '#FFFFFF', 'rgba(255, 255, 255, 210)'
        else:
            bg, bd, fg, muted = '#F5F3FC', '#DDD6F0', '#262438', '#6B6682'

        self.setStyleSheet(
            f'QFrame#chat-file-chip {{ background: {bg}; border: 1px solid {bd}; border-radius: 8px; }}'
            f'QFrame#chat-file-chip:hover {{ border-color: {"#FFFFFF" if on_dark_bubble else "#6C58D9"}; }}'
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(7, 2, 6 if removable else 8, 2)
        lay.setSpacing(6)

        ico = QLabel(self)
        ico.setPixmap(file_type_icon(name, is_dir=False).pixmap(QSize(16, 16)))
        ico.setStyleSheet('background: transparent; border: none;')
        lay.addWidget(ico, 0)

        short = name if len(name) <= 28 else f'{name[:14]}…{name[-11:]}'
        name_lbl = QLabel(short, self)
        name_lbl.setStyleSheet(f'color: {fg}; font-size: 12px; font-weight: 500; background: transparent; border: none;')
        lay.addWidget(name_lbl, 0)

        if badge:
            badge_lbl = QLabel(badge, self)
            badge_lbl.setStyleSheet(f'color: {muted}; font-size: 11px; background: transparent; border: none;')
            lay.addWidget(badge_lbl, 0)

        if removable:
            rm = QToolButton(self)
            rm.setText('×')
            rm.setFixedSize(18, 18)
            rm.setCursor(Qt.CursorShape.PointingHandCursor)
            rm.setToolTip('移除附件')
            rm.setStyleSheet(
                'QToolButton {'
                '  background: transparent; color: #75708E; border: none; border-radius: 9px; font-size: 13px;'
                '}'
                'QToolButton:hover { background: rgba(220, 38, 38, 24); color: #DC2626; }'
            )
            rm.clicked.connect(self.remove_clicked.emit)
            lay.addWidget(rm, 0)

        tip = str(att.get('path') or att.get('rel') or name)
        if badge:
            tip = f'{tip}\n{badge}'
        self.setToolTip(tip)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ComposerAttachmentStrip(QWidget):
    """Visual attachment bar above composer input: clickable thumbnails + file chips with remove ×."""

    remove_requested = pyqtSignal(str, int)  # (kind: 'image'|'file', index)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName('composer-attachment-strip')
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 2)
        self._layout.setSpacing(8)
        self._layout.addStretch(1)
        self.hide()

    def set_attachments(self, files: list[dict], images: list[dict], *, workspace_dir: str = '') -> None:
        while self._layout.count() > 1:
            item = self._layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.hide()
                w.deleteLater()

        count = 0
        for idx, img in enumerate(images or ()):
            att = dict(img, kind='image')
            card = _ClickableThumbCard(
                att,
                workspace_dir=workspace_dir,
                thumb_w=62,
                thumb_h=62,
                removable=True,
                on_dark_bubble=False,
                parent=self,
            )
            card.clicked.connect(lambda a=att, ws=workspace_dir: open_attachment_preview(self.window(), a, workspace_dir=ws))
            card.remove_clicked.connect(lambda i=idx: self.remove_requested.emit('image', i))
            self._layout.insertWidget(count, card, 0, Qt.AlignmentFlag.AlignVCenter)
            count += 1

        for idx, f in enumerate(files or ()):
            att = dict(f, kind='file')
            chip = _ClickableFileChip(att, removable=True, on_dark_bubble=False, parent=self)
            chip.clicked.connect(lambda a=att, ws=workspace_dir: open_attachment_preview(self.window(), a, workspace_dir=ws))
            chip.remove_clicked.connect(lambda i=idx: self.remove_requested.emit('file', i))
            self._layout.insertWidget(count, chip, 0, Qt.AlignmentFlag.AlignVCenter)
            count += 1

        self.setVisible(count > 0)


class MessageAttachmentStrip(QWidget):
    """Inline clickable image thumbnails and file chips inside a sent user MessageBubble."""

    def __init__(
        self,
        attachments: list[dict],
        *,
        workspace_dir: str = '',
        on_dark_bubble: bool = True,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName('message-attachment-strip')
        self._preferred_width = 0
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 2)
        root.setSpacing(6)

        images = [a for a in (attachments or ()) if isinstance(a, dict) and str(a.get('kind') or '') == 'image']
        files = [a for a in (attachments or ()) if isinstance(a, dict) and str(a.get('kind') or '') != 'image']

        if images:
            img_row = QHBoxLayout()
            img_row.setContentsMargins(0, 0, 0, 0)
            img_row.setSpacing(8)
            row_w = 0
            for img in images:
                card = _ClickableThumbCard(
                    img,
                    workspace_dir=workspace_dir,
                    thumb_w=168,
                    thumb_h=116,
                    removable=False,
                    on_dark_bubble=on_dark_bubble,
                    parent=self,
                )
                card.clicked.connect(
                    lambda a=dict(img), ws=workspace_dir: open_attachment_preview(self.window(), a, workspace_dir=ws)
                )
                img_row.addWidget(card, 0, Qt.AlignmentFlag.AlignVCenter)
                row_w += card.sizeHint().width() + 8
            img_row.addStretch(1)
            root.addLayout(img_row)
            self._preferred_width = max(self._preferred_width, row_w)

        if files:
            file_row = QHBoxLayout()
            file_row.setContentsMargins(0, 0, 0, 0)
            file_row.setSpacing(6)
            row_w = 0
            for f in files:
                chip = _ClickableFileChip(
                    f,
                    removable=False,
                    on_dark_bubble=on_dark_bubble,
                    parent=self,
                )
                chip.clicked.connect(
                    lambda a=dict(f), ws=workspace_dir: open_attachment_preview(self.window(), a, workspace_dir=ws)
                )
                file_row.addWidget(chip, 0, Qt.AlignmentFlag.AlignVCenter)
                row_w += chip.sizeHint().width() + 6
            file_row.addStretch(1)
            root.addLayout(file_row)
            self._preferred_width = max(self._preferred_width, row_w)

    def preferred_content_width(self) -> int:
        return max(self._preferred_width, self.sizeHint().width())


def _encode_qimage_bytes(image: QImage, fmt: str, quality: int = -1) -> bytes:
    arr = QByteArray()
    buf = QBuffer(arr)
    if not buf.open(QIODevice.OpenModeFlag.WriteOnly):
        return b''
    try:
        ok = image.save(buf, fmt, quality)
    finally:
        buf.close()
    return bytes(arr) if ok else b''


def _flatten_alpha_for_jpeg(image: QImage) -> QImage:
    if not image.hasAlphaChannel():
        return image.convertToFormat(QImage.Format.Format_RGB32)
    flat = QImage(image.size(), QImage.Format.Format_RGB32)
    flat.fill(Qt.GlobalColor.white)
    painter = QPainter(flat)
    painter.drawImage(0, 0, image)
    painter.end()
    return flat


def save_pasted_image(
    image: QImage,
    target_dir: str,
    *,
    max_bytes: int = 3 * 1024 * 1024,
    cancel_cb=None,
) -> dict:
    """将剪贴板 QImage 保存为应用私有目录中的本地图片文件（不写入用户代码工作区）。

    优先无损保存 PNG 以保证截图文字清晰；若体积超出 ``max_bytes``，自动转为高质 JPEG 并按需等比缩放。
    """
    if image is None or not isinstance(image, QImage) or image.isNull():
        return {'ok': False, 'error': '剪贴板图片无效'}
    limit = max(64 * 1024, int(max_bytes or (3 * 1024 * 1024)))

    raw = _encode_qimage_bytes(image, 'PNG')
    ext = '.png'
    mime = 'image/png'
    compressed = False

    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True}
    if not raw or len(raw) > limit:
        base_rgb = _flatten_alpha_for_jpeg(image)
        best = b''
        candidates = [
            (base_rgb, 88),
            (base_rgb, 78),
        ]
        for max_edge in (2560, 1920, 1280):
            if max(base_rgb.width(), base_rgb.height()) > max_edge:
                scaled = base_rgb.scaled(
                    max_edge,
                    max_edge,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                candidates.append((scaled, 82))
                candidates.append((scaled, 72))
        for img_cand, quality in candidates:
            if cancel_cb and cancel_cb():
                return {'ok': False, 'cancelled': True}
            encoded = _encode_qimage_bytes(img_cand, 'JPEG', quality)
            if encoded and len(encoded) <= limit:
                best = encoded
                break
        if not best:
            return {'ok': False, 'error': f'截图体积过大，无法压缩到 {_format_bytes(limit)} 以内'}
        raw = best
        ext = '.jpg'
        mime = 'image/jpeg'
        compressed = True

    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True}
    os.makedirs(target_dir, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'screenshot_{stamp}_{uuid.uuid4().hex[:6]}{ext}'
    final_path = os.path.join(target_dir, filename)
    tmp_path = f'{final_path}.{uuid.uuid4().hex[:6]}.tmp'
    try:
        with open(tmp_path, 'wb') as fh:
            fh.write(raw)
        os.replace(tmp_path, final_path)
    except OSError as exc:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return {'ok': False, 'error': f'保存粘贴截图失败：{exc}'}

    return {
        'ok': True,
        'path': final_path,
        'name': filename,
        'size': len(raw),
        'mime': mime,
        'compressed': compressed,
    }


def _compress_qimage_for_budget(
    raw: bytes, target_bytes: int, *, max_edge: int = 1600, cancel_cb=None,
) -> tuple[bytes, str] | None:
    """使用 PyQt6 QImage 将大图等比缩放并转高质 JPEG，使其稳妥落在网关单次请求体积预算内。"""
    img = QImage()
    if not img.loadFromData(raw) or img.isNull():
        return None
    base_rgb = _flatten_alpha_for_jpeg(img)
    ladder = [
        (max_edge, 82),
        (max_edge, 72),
        (1280, 74),
        (1280, 62),
        (1024, 66),
        (1024, 54),
        (800, 58),
        (800, 46),
        (640, 48),
        (512, 42),
        (384, 36),
    ]
    smallest: bytes = b''
    for edge, quality in ladder:
        if cancel_cb and cancel_cb():
            return None
        cand = base_rgb
        if max(cand.width(), cand.height()) > edge:
            cand = base_rgb.scaled(
                edge,
                edge,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        encoded = _encode_qimage_bytes(cand, 'JPEG', quality)
        if not encoded:
            continue
        if not smallest or len(encoded) < len(smallest):
            smallest = encoded
        if len(encoded) <= target_bytes:
            return encoded, 'image/jpeg'
    if smallest:
        return smallest, 'image/jpeg'
    return None


def _extract_raw_image_bytes(item) -> tuple[bytes, str]:
    """从文件路径或附件 dict 读取原始字节及 MIME；绝不修改磁盘原图。"""
    from tools.workbench.tools_media import _detect_image_mime
    path = ''
    data_uri = ''
    if isinstance(item, dict):
        path = str(item.get('path') or '').strip()
        data_uri = str(item.get('data_uri') or '').strip()
    elif isinstance(item, str):
        path = item.strip()
    from tools.workbench.sandbox import MAX_VISION_ATTACHMENT_BYTES
    if path and os.path.isfile(path) and not data_uri:
        try:
            with open(path, 'rb') as fh:
                raw = fh.read(MAX_VISION_ATTACHMENT_BYTES + 1)
            if raw:
                ext = os.path.splitext(path)[1].lower()
                return raw, _detect_image_mime(ext, raw)
        except OSError:
            pass
    if data_uri.startswith('data:') and ',' in data_uri:
        header, b64_part = data_uri.split(',', 1)
        try:
            raw = base64.b64decode(b64_part)
            if raw:
                mime = header[5:].split(';', 1)[0].strip() or _detect_image_mime('', raw)
                return raw, mime
        except Exception:
            pass
    return b'', ''


def prepare_vision_data_uris(
    items: list,
    *,
    max_total_raw_bytes: int = 540 * 1024,
    payload_text_bytes: int = 0,
    max_edge: int = 1600,
    cancel_cb=None,
) -> list[dict]:
    """为即将发往多模态模型的图片列表构造 Nginx-safe Base64 Data URL。

    策略：
    - 仅在内存中压缩 HTTP 传输载荷，绝不改动用户本地原图与灯箱高清预览；
    - 本轮原图总大小已落在预算内时直接无损透传原图字节；
    - 超出预算时按原图从小到大分配额度（小截图直传，把剩余预算自动让给大图），
      对超出单张额度的大图自动缩放并压缩为 JPEG，避免内网 Nginx 默认 1 MB 上限触发 HTTP 413。
    """
    if not items:
        return []
    # 动态扣除正文 JSON 体积：按 920 KB 总 HTTP 体留出 ~100 KB 富余（< Nginx 默认 1024 KB）
    from tools.workbench.sandbox import MAX_VISION_ATTACHMENT_BYTES, MAX_VISION_TOTAL_BYTES
    from tools.workbench.tools_media import has_valid_image_signature
    available = 920 * 1024 - max(0, int(payload_text_bytes or 0))
    budget = min(int(max_total_raw_bytes), int(available * 0.72))
    if budget <= 0:
        return []

    loaded: list[tuple[int, bytes, str]] = []
    for idx, item in enumerate(items):
        if cancel_cb and cancel_cb():
            return []
        raw, mime = _extract_raw_image_bytes(item)
        # Sending only a subset would break the mapping between image labels and bytes.
        if not raw or len(raw) > MAX_VISION_ATTACHMENT_BYTES or not has_valid_image_signature(raw[:16]):
            return []
        loaded.append((idx, raw, mime or 'image/png'))

    total_raw = sum(len(raw) for _idx, raw, _mime in loaded)
    results: dict[int, dict] = {}
    if total_raw > MAX_VISION_TOTAL_BYTES:
        return []
    if total_raw <= budget:
        for idx, raw, mime in loaded:
            b64 = base64.b64encode(raw).decode('ascii')
            results[idx] = {
                'ok': True,
                'data_uri': f'data:{mime};base64,{b64}',
                'mime': mime,
                'orig_size': len(raw),
                'wire_size': len(raw),
                'compressed': False,
            }
    else:
        ordered = sorted(loaded, key=lambda t: len(t[1]))
        remaining = budget
        rem_count = len(ordered)
        for idx, raw, mime in ordered:
            if cancel_cb and cancel_cb():
                return []
            target = remaining // rem_count
            wire_raw = raw
            wire_mime = mime
            compressed = False
            if len(raw) > target:
                comp = _compress_qimage_for_budget(raw, target, max_edge=max_edge, cancel_cb=cancel_cb)
                if comp is None or len(comp[0]) > target:
                    return []
                wire_raw, wire_mime = comp
                compressed = True
            b64 = base64.b64encode(wire_raw).decode('ascii')
            results[idx] = {
                'ok': True,
                'data_uri': f'data:{wire_mime};base64,{b64}',
                'mime': wire_mime,
                'orig_size': len(raw),
                'wire_size': len(wire_raw),
                'compressed': compressed,
            }
            remaining = max(0, remaining - len(wire_raw))
            rem_count -= 1

    if sum(len(item['data_uri']) for item in results.values()) > available:
        return []
    return [results[i] for i in range(len(items))]
