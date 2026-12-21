# -*- coding: utf-8 -*-
"""可折叠的格式化文本编辑器。

- 左侧：折叠标记（+/-）
- 右侧：CodeGlance 风格缩略导航（可拖拽滚动 / 拖宽）
"""

from __future__ import annotations

from PyQt6.QtCore import QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QTextFormat
from PyQt6.QtWidgets import QPlainTextEdit, QTextEdit, QWidget

from tools.code_folding import compute_fold_regions, lines_hidden_by_collapsed
from ui.code_glance import CodeGlanceBar


class _FoldMargin(QWidget):
    """左侧折叠标记栏。"""

    def __init__(self, editor: 'FoldablePlainTextEdit'):
        super().__init__(editor)
        self._editor = editor
        self.setObjectName('fold-margin')
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def sizeHint(self) -> QSize:
        return QSize(self._editor.fold_margin_width(), 0)

    def paintEvent(self, event):
        self._editor.paint_fold_margin(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._editor.is_fold_column_x(event.position().x()):
                self._editor.toggle_fold_at_y(event.position().y())
        super().mousePressEvent(event)


class FoldablePlainTextEdit(QPlainTextEdit):
    """带行号、折叠边栏、差异标记与右侧缩略图的 QPlainTextEdit。"""

    folds_changed = pyqtSignal()
    zoom_requested = pyqtSignal(int)

    def __init__(
        self,
        parent=None,
        *,
        fold_mode: str = 'auto',
        glance: bool = True,
        show_line_numbers: bool = True,
    ):
        super().__init__(parent)
        self._fold_mode = fold_mode
        self._show_line_numbers = bool(show_line_numbers)
        self._regions: list[tuple[int, int]] = []
        self._region_map: dict[int, int] = {}
        self._collapsed: set[int] = set()
        self._rebuild_timer = QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.setInterval(280)
        self._rebuild_timer.timeout.connect(self._rebuild_folds_keep_collapsed)
        self._updating_visibility = False
        self._glance_enabled = bool(glance)
        self._search_selections: list = []
        self._diff_selections: list = []
        self._gutter_markers: dict[int, QColor] = {}
        # 缩进参考线：每级缩进画一条淡竖线（0 表示关闭）
        self._indent_guide_step = 2

        self._fold_margin = _FoldMargin(self)
        self._fold_margin.show()
        self._glance = CodeGlanceBar(self) if self._glance_enabled else None
        # 初始无内容时不展示右侧缩略条，避免未布局时错贴到左侧
        if self._glance is not None:
            self._glance.hide()

        self.blockCountChanged.connect(self._update_margin_width)
        self.updateRequest.connect(self._on_update_request)
        self.cursorPositionChanged.connect(self._highlight_current_line)
        self.textChanged.connect(self._on_text_changed)

        self._update_margin_width(0)
        self._highlight_current_line()

    # ── public API ──────────────────────────────────────

    def set_indent_guide_step(self, spaces: int):
        """设置参考线间隔（空格数）；0 关闭参考线。"""
        self._indent_guide_step = max(0, int(spaces))
        self.viewport().update()

    def paintEvent(self, event):  # noqa: N802 — Qt API
        super().paintEvent(event)
        step = self._indent_guide_step
        if step <= 0:
            return
        space = self.fontMetrics().horizontalAdvance(' ')
        if space <= 0:
            return
        offset = self.contentOffset()
        base_x = offset.x() + self.document().documentMargin()
        color = QColor(self.palette().color(self.foregroundRole()))
        color.setAlpha(46)
        painter = QPainter(self.viewport())
        painter.setPen(color)
        bottom = event.rect().bottom()
        block = self.firstVisibleBlock()
        tab = max(1, self.tabStopDistance() / space) if hasattr(self, 'tabStopDistance') else 4
        while block.isValid():
            geometry = self.blockBoundingGeometry(block).translated(offset)
            if geometry.top() > bottom:
                break
            if block.isVisible():
                text = block.text()
                width = 0
                for ch in text:
                    if ch == ' ':
                        width += 1
                    elif ch == '\t':
                        width += int(tab)
                    else:
                        break
                if width < len(text):  # 空白行不画
                    for level in range(1, width // step + 1):
                        x = int(base_x + (level - 1) * step * space + space * 0.5)
                        painter.drawLine(x, int(geometry.top()), x, int(geometry.bottom()))
            block = block.next()
        painter.end()

    def _line_number_width(self) -> int:
        if not self._show_line_numbers:
            return 0
        digits = max(2, len(str(max(1, self.blockCount()))))
        char_w = max(7, self.fontMetrics().horizontalAdvance('9'))
        return digits * char_w + 10

    def fold_margin_width(self) -> int:
        return self._line_number_width() + self._fold_column_width()

    def is_fold_column_x(self, x: float) -> bool:
        if not self._show_line_numbers:
            return True
        return x >= self._line_number_width() - 2

    def set_line_numbers_visible(self, visible: bool):
        self._show_line_numbers = bool(visible)
        self._update_margin_width()
        self._fold_margin.update()

    def set_gutter_markers(self, line_colors: dict[int, QColor] | None):
        """设置左侧差异色条（键为 0-based 行号）。"""
        self._gutter_markers = dict(line_colors or {})
        self._fold_margin.update()

    def set_diff_selections(self, selections: list | None):
        """差异高亮层（位于当前行底色之上、搜索命中之下）。"""
        self._diff_selections = list(selections or [])
        self._refresh_extra_selections()

    def scroll_to_line(self, line_1based: int, *, center: bool = True) -> None:
        """展开所在折叠块并将视口定位到指定 1-based 行。"""
        block_no = max(0, min(self.blockCount() - 1, int(line_1based) - 1))
        changed = False
        for start, end in self._regions:
            if start < block_no <= end and start in self._collapsed:
                self._collapsed.discard(start)
                changed = True
        if changed:
            self._apply_visibility()
        block = self.document().findBlockByNumber(block_no)
        if not block.isValid():
            return
        cursor = self.textCursor()
        cursor.setPosition(block.position())
        self.setTextCursor(cursor)
        if center:
            self.centerCursor()
        else:
            self.ensureCursorVisible()

    def glance_width(self) -> int:
        """仅当缩略条实际应显示时占用右边距。"""
        if not self._glance_should_show():
            return 0
        # 用内部宽度，勿依赖 isVisible（布局前可能仍为 hidden）
        return max(0, int(getattr(self._glance, '_width', 0) or 0))

    def _has_glance_content(self) -> bool:
        return bool((self.toPlainText() or '').strip())

    def _glance_should_show(self) -> bool:
        """用户开启 + 有正文 + 宽度够贴右侧。"""
        if not self._glance_enabled or self._glance is None:
            return False
        if not self._has_glance_content():
            return False
        # 过窄时不强行显示，否则会叠到左折叠栏
        cr = self.contentsRect()
        need = self.fold_margin_width() + self._glance._width + 48
        return cr.width() >= need

    def set_glance_visible(self, visible: bool):
        self._glance_enabled = bool(visible)
        if self._glance is None and self._glance_enabled:
            self._glance = CodeGlanceBar(self)
            self._glance.hide()
        self._update_margin_width()
        self._layout_side_bars()

    def set_fold_mode(self, mode: str):
        self._fold_mode = mode or 'auto'
        self.rebuild_folds(expand_all=False)

    def fold_regions(self) -> list[tuple[int, int]]:
        return list(self._regions)

    def collapsed_starts(self) -> set[int]:
        return set(self._collapsed)

    def rebuild_folds(self, *, expand_all: bool = False):
        """根据当前文本重算折叠区。"""
        text = self.toPlainText()
        self._regions = compute_fold_regions(text, mode=self._fold_mode)
        self._region_map = {s: e for s, e in self._regions}
        if expand_all:
            self._collapsed.clear()
        else:
            valid = set(self._region_map)
            self._collapsed = {s for s in self._collapsed if s in valid}
        self._apply_visibility()
        self._fold_margin.update()
        if self._glance is not None:
            self._glance.invalidate()
        self.folds_changed.emit()

    def expand_all_folds(self):
        self._collapsed.clear()
        self._apply_visibility()
        self._fold_margin.update()
        if self._glance is not None:
            self._glance.update()
        self.folds_changed.emit()

    def collapse_all_folds(self):
        self._collapsed = set(self._region_map.keys())
        self._apply_visibility()
        self._fold_margin.update()
        if self._glance is not None:
            self._glance.update()
        self.folds_changed.emit()

    def collapse_to_depth(self, max_depth: int = 1):
        """保留浅层展开：仅折叠深度 >= max_depth 的块。"""
        depths = {}
        for start, end in self._regions:
            depth = 0
            for s2, e2 in self._regions:
                if s2 < start and e2 >= end:
                    depth += 1
            depths[start] = depth
        self._collapsed = {s for s, d in depths.items() if d >= max_depth}
        self._apply_visibility()
        self._fold_margin.update()
        if self._glance is not None:
            self._glance.update()
        self.folds_changed.emit()

    def toggle_fold_at_line(self, line: int) -> bool:
        """切换某行起点的折叠；若该行不是折叠点返回 False。"""
        if line not in self._region_map:
            candidates = [s for s, e in self._regions if s <= line <= e and s in self._region_map]
            if not candidates:
                return False
            line = max(candidates)
            if line not in self._region_map:
                return False
        if line in self._collapsed:
            self._collapsed.discard(line)
        else:
            self._collapsed.add(line)
        self._apply_visibility()
        self._fold_margin.update()
        if self._glance is not None:
            self._glance.update()
        self.folds_changed.emit()
        return True

    def toggle_fold_at_y(self, y: float):
        block = self.firstVisibleBlock()
        offset = self.contentOffset()
        while block.isValid():
            geo = self.blockBoundingGeometry(block).translated(offset)
            if geo.top() <= y < geo.bottom():
                self.toggle_fold_at_line(block.blockNumber())
                return
            if geo.top() > y:
                return
            block = block.next()

    def setPlainText(self, text: str):  # noqa: N802 — Qt API
        super().setPlainText(text or '')
        self.rebuild_folds(expand_all=True)
        if self._glance is not None:
            self._glance.invalidate()

    # ── margin / layout ─────────────────────────────────

    def _update_margin_width(self, _count=0):
        left = self.fold_margin_width()
        right = self.glance_width()
        self.setViewportMargins(left, 0, right, 0)
        self._layout_side_bars()

    def _layout_side_bars(self):
        cr = self.contentsRect()
        if cr.width() <= 0 or cr.height() <= 0:
            return
        left_w = self.fold_margin_width()
        self._fold_margin.setGeometry(QRect(cr.left(), cr.top(), left_w, cr.height()))
        self._fold_margin.show()
        self._fold_margin.raise_()

        if self._glance is None:
            return
        show = self._glance_should_show()
        if not show:
            # 无内容或过窄：彻底藏到不可见，避免错贴到左侧
            self._glance.hide()
            return

        right_w = max(1, int(self._glance._width))
        # 贴编辑器右缘；x 不得侵入左侧折叠栏
        x = cr.left() + cr.width() - right_w
        min_x = cr.left() + left_w
        if x < min_x:
            self._glance.hide()
            return
        self._glance.setGeometry(QRect(x, cr.top(), right_w, cr.height()))
        self._glance.show()
        self._glance.raise_()

    def _on_update_request(self, rect: QRect, dy: int):
        if dy:
            self._fold_margin.scroll(0, dy)
        else:
            self._fold_margin.update(0, rect.y(), self._fold_margin.width(), rect.height())
        if self._glance is not None and self._glance.isVisible():
            self._glance.update()
        if rect.contains(self.viewport().rect()):
            self._update_margin_width()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_side_bars()

    def showEvent(self, event):
        super().showEvent(event)
        # 首次显示时 contentsRect 才可靠，再摆一次右侧条
        self._update_margin_width()

    def paint_fold_margin(self, event):
        painter = QPainter(self._fold_margin)
        try:
            from ui.theme_manager import ThemeManager
            pal = ThemeManager.instance().palette()
            bg = QColor(pal.get('CODE_BG', pal.get('SURFACE_MUTED', '#F0F2F5')))
            border = QColor(pal.get('BORDER', '#D0D5DD'))
            icon = QColor(pal.get('PRIMARY', '#2F6FED'))
            icon_muted = QColor(pal.get('TEXT_MUTED', '#667085'))
        except Exception:
            bg = QColor('#F3F4F6')
            border = QColor('#D0D5DD')
            icon = QColor('#2F6FED')
            icon_muted = QColor('#667085')

        painter.fillRect(event.rect(), bg)
        painter.setPen(border)
        painter.drawLine(
            self._fold_margin.width() - 1,
            event.rect().top(),
            self._fold_margin.width() - 1,
            event.rect().bottom(),
        )

        block = self.firstVisibleBlock()
        offset = self.contentOffset()
        top = self.blockBoundingGeometry(block).translated(offset).top()
        bottom = top + self.blockBoundingRect(block).height()

        fold_w = self._fold_column_width()
        num_w = self._line_number_width()
        total_w = self._fold_margin.width()
        cur_line = self.textCursor().blockNumber()

        base_font = self.font()
        num_font = QFont(base_font)
        if base_font.pixelSize() > 0:
            num_font.setPixelSize(max(8, base_font.pixelSize() - 1))
        else:
            num_font.setPointSize(max(8, base_font.pointSize() - 1))
        num_font.setBold(False)

        mark_font = QFont(base_font)
        if base_font.pixelSize() > 0:
            mark_font.setPixelSize(max(8, base_font.pixelSize() - 1))
        else:
            mark_font.setPointSize(max(8, base_font.pointSize() - 1))
        mark_font.setBold(True)

        box_size = max(12, min(18, fold_w - 6))

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                line = block.blockNumber()
                marker = self._gutter_markers.get(line)
                if marker is not None:
                    painter.fillRect(QRect(0, int(top), 3, max(1, int(bottom - top))), marker)
                if self._show_line_numbers and num_w > 0:
                    painter.setFont(num_font)
                    painter.setPen(icon if line == cur_line else icon_muted)
                    painter.drawText(
                        QRect(3, int(top), max(0, num_w - 7), max(1, int(bottom - top))),
                        int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                        str(line + 1),
                    )
                if line in self._region_map:
                    collapsed = line in self._collapsed
                    mark = '+' if collapsed else '−'
                    box_x = max(0, total_w - fold_w) + (fold_w - box_size) // 2
                    box = QRect(
                        box_x,
                        int(top + (bottom - top - box_size) / 2),
                        box_size,
                        box_size,
                    )
                    painter.setFont(mark_font)
                    painter.setPen(icon if collapsed else icon_muted)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRect(box)
                    painter.drawText(box, int(Qt.AlignmentFlag.AlignCenter), mark)
            block = block.next()
            top = bottom
            bottom = top + self.blockBoundingRect(block).height()
        painter.end()

    def set_search_selections(self, selections: list | None):
        """搜索高亮（与当前行高亮合并，避免互相覆盖）。"""
        self._search_selections = list(selections or [])
        self._refresh_extra_selections()

    def _highlight_current_line(self):
        self._refresh_extra_selections()
        self._fold_margin.update()
        if self._glance is not None:
            self._glance.update()

    def _refresh_extra_selections(self):
        extras: list = []
        if not self.isReadOnly():
            sel = QTextEdit.ExtraSelection()
            try:
                from ui.theme_manager import ThemeManager
                pal = ThemeManager.instance().palette()
                color = QColor(pal.get('SURFACE_MUTED', '#F5F7FA'))
            except Exception:
                color = QColor('#F5F7FA')
            color.setAlpha(90)
            sel.format.setBackground(color)
            sel.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            sel.cursor = self.textCursor()
            sel.cursor.clearSelection()
            extras.append(sel)
        if self._diff_selections:
            extras.extend(self._diff_selections)
        if self._search_selections:
            extras.extend(self._search_selections)
        self.setExtraSelections(extras)

    # ── fold apply ──────────────────────────────────────

    def _on_text_changed(self):
        if self._updating_visibility:
            return
        if self._collapsed:
            self._collapsed.clear()
            self._apply_visibility()
        # 内容从空→有 / 有→空 时刷新右侧缩略条显隐
        self._update_margin_width()
        self._rebuild_timer.start()

    def _rebuild_folds_keep_collapsed(self):
        self.rebuild_folds(expand_all=False)

    def _apply_visibility(self):
        hidden = lines_hidden_by_collapsed(self._regions, self._collapsed)
        doc = self.document()
        self._updating_visibility = True
        try:
            block = doc.firstBlock()
            while block.isValid():
                line = block.blockNumber()
                visible = line not in hidden
                if block.isVisible() != visible:
                    block.setVisible(visible)
                block = block.next()
            self.viewport().update()
            self.document().markContentsDirty(0, self.document().characterCount())
            self._update_margin_width()
            cursor = self.textCursor()
            if not cursor.block().isVisible():
                b = cursor.block()
                while b.isValid() and not b.isVisible():
                    b = b.previous()
                if b.isValid():
                    cursor.setPosition(b.position())
                    self.setTextCursor(cursor)
        finally:
            self._updating_visibility = False
            self._fold_margin.update()
            if self._glance is not None:
                self._glance.update()

    def _fold_column_width(self) -> int:
        font = self.font()
        px = font.pixelSize() if font.pixelSize() > 0 else max(10, int(font.pointSize() * 1.33))
        box_size = max(12, min(18, int(px * 0.85)))
        return max(18, box_size + 6)

    def on_font_zoom_changed(self) -> None:
        """字号变化后刷新行号栏宽、折叠槽、缩进参考线与右侧缩略图视口。"""
        self._update_margin_width()
        self._fold_margin.update()
        self.viewport().update()
        if self._glance is not None:
            self._glance.update()
        QTimer.singleShot(0, self._update_margin_width)

    def wheelEvent(self, event):  # noqa: N802 — Qt API
        if bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            angle_y = event.angleDelta().y()
            pixel_y = event.pixelDelta().y() if angle_y == 0 else 0
            delta = angle_y if angle_y != 0 else pixel_y
            if delta != 0:
                steps = int(delta / 120) if angle_y != 0 and abs(angle_y) >= 120 else (1 if delta > 0 else -1)
                if getattr(self, '_has_external_zoom_handler', False):
                    self.zoom_requested.emit(steps)
                else:
                    self.zoomIn(steps)
                    self.on_font_zoom_changed()
                event.accept()
                return
        super().wheelEvent(event)
