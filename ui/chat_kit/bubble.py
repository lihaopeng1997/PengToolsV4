# -*- coding: utf-8 -*-
"""One chat message: thinking, tools, markdown, phase, or an error card."""

from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
    QToolTip, QVBoxLayout, QWidget,
)

from tools.ai_events import ReasoningBuffer, phase_label, tool_label
from ui.chat_kit.markdown import MarkdownBody


class ThinkingBlock(QFrame):
    """In-memory thinking. There is no save method."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('chat-thinking')
        self.buffer = ReasoningBuffer()
        self._seconds = 0
        self._running = False
        self._user_opened = False
        self._expanded = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 4, 0, 4)
        layout.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._dot = QLabel()
        self._dot.setObjectName('chat-breath')
        self._dot.setFixedSize(8, 8)
        self.title = QLabel(self._title())
        self.title.setObjectName('chat-thinking-title')
        self.title.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title.mousePressEvent = self._toggle  # noqa: assignment
        head.addWidget(self._dot, 0)
        head.addWidget(self.title, 1)
        layout.addLayout(head)
        self.body = QLabel()
        self.body.setTextFormat(Qt.TextFormat.PlainText)
        self.body.setObjectName('chat-thinking-body')
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.hide()
        layout.addWidget(self.body)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self.hide()

    def add_delta(self, text: str, *, expand: bool = True) -> None:
        self.buffer.add(text)
        self.show()
        self._running = True
        self._dot.show()
        if not self._timer.isActive():
            self._timer.start()
        if expand:
            self._open_body()
        self._refresh()

    def collapse(self) -> None:
        self._running = False
        self._timer.stop()
        self._dot.hide()
        self._refresh()
        if self._user_opened:
            return
        self._expanded = False
        self.body.hide()

    def is_expanded(self) -> bool:
        return self._expanded

    def text(self) -> str:
        return self.buffer.text()

    def _toggle(self, event) -> None:
        if self.body.isVisible():
            self._user_opened = False
            self.body.hide()
        else:
            self._user_opened = True
            self._open_body()
        if event is not None:
            event.accept()

    def _open_body(self) -> None:
        self._expanded = True
        self.body.setText(self.buffer.text())
        self.body.show()
        self._refresh()

    def _tick(self) -> None:
        if self._running:
            self._seconds += 1
            self._refresh()

    def _refresh(self) -> None:
        self.title.setText(self._title())
        if self.body.isVisible():
            self.body.setText(self.buffer.text())

    def _title(self) -> str:
        return f'思考过程 · {self._seconds} 秒 · {len(self.buffer.text())} 字'


class ToolStepLine(QWidget):
    """One tool row. Internal ids are never shown."""

    def __init__(self, tool: str, target: str = '', state: str = 'running', seconds: float | None = 0,
                 call_id: str = '', parent=None, *, label: str = ''):
        super().__init__(parent)
        self.setObjectName('chat-tool-step')
        self._tool = str(tool or '')
        self._label = label
        self._target = str(target or '')
        self._seconds = seconds
        self._call_id = str(call_id or '')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(8)
        self.mark = QLabel(self._mark(state))
        self.mark.setObjectName('chat-tool-mark')
        self._state = self._normalize(state)
        self.setProperty('state', self._state)
        self.mark.setProperty('state', self._state)
        self.caption = QLabel(self._caption())
        self.caption.setTextFormat(Qt.TextFormat.PlainText)
        self.caption.setWordWrap(True)
        self.caption.setObjectName('chat-tool-caption')
        self.duration_label = QLabel(self._duration_text())
        self.duration_label.setObjectName('chat-tool-duration')
        layout.addWidget(self.mark, 0)
        layout.addWidget(self.caption, 1)
        layout.addWidget(self.duration_label, 0)
        self._polish(self)
        self._polish(self.mark)

    def text(self) -> str:
        return self.caption.text()

    def set_state(self, state: str, seconds: float | None = None) -> None:
        self._state = self._normalize(state)
        self._seconds = seconds
        self.setProperty('state', self._state)
        self.mark.setProperty('state', self._state)
        self.mark.setText(self._mark(state))
        self.caption.setText(self._caption())
        self.duration_label.setText(self._duration_text())
        self._polish(self)
        self._polish(self.mark)

    def _duration_text(self) -> str:
        if self._seconds is None:
            return ''
        return _duration(self._seconds)

    def _caption(self) -> str:
        label = self._label or tool_label(self._tool)
        target = self._target.strip()
        prefix = '工具调用完成：' if self._state == 'ok' else ('工具调用失败：' if self._state == 'failed' else '')
        pieces = [f'{prefix}{label}' if prefix else label]
        if target:
            pieces.append(target)
        return ' '.join(pieces)

    @staticmethod
    def _normalize(state: str) -> str:
        key = str(state or '').strip().lower()
        if key in {'ok', 'success', 'done', 'succeeded'}:
            return 'ok'
        if key in {'failed', 'error', 'fail'}:
            return 'failed'
        if key == 'recorded':
            return 'recorded'
        return 'running'

    @staticmethod
    def _mark(state: str) -> str:
        key = ToolStepLine._normalize(state)
        if key == 'ok':
            return '✓'
        if key == 'failed':
            return '!'
        if key == 'recorded':
            return '•'
        return '…'

    @staticmethod
    def _polish(widget) -> None:
        _polish(widget)


def _polish(widget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


class PhaseLine(QWidget):
    """Running phase. The label is always the Chinese phase name."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('chat-phase-line')
        self._seconds = 0
        self._state = ''
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self._dot = QLabel()
        self._dot.setObjectName('chat-breath')
        self._dot.setFixedSize(8, 8)
        self.caption = QLabel('')
        self.caption.setObjectName('chat-phase')
        layout.addWidget(self._dot, 0)
        layout.addWidget(self.caption, 1)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self.hide()

    def set_state(self, state: str) -> None:
        self._state = str(state or '')
        self._seconds = 0
        self.caption.setText(self.display_text())
        self.show()
        if not self._timer.isActive():
            self._timer.start()

    def display_text(self) -> str:
        return f'{phase_label(self._state)} · {self._seconds} 秒'

    def stop(self) -> None:
        self._timer.stop()
        self.hide()

    def _tick(self) -> None:
        self._seconds += 1
        self.caption.setText(self.display_text())


class ErrorCard(QFrame):
    retry_requested = pyqtSignal()
    copy_requested = pyqtSignal(str)

    def __init__(self, reason: str = '', tip: str = '', parent=None):
        super().__init__(parent)
        self.setObjectName('chat-error-card')
        self._reason = str(reason or '')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        title = QLabel('没有得到回答')
        title.setObjectName('chat-error-title')
        self.reason = QLabel(self._reason)
        self.reason.setTextFormat(Qt.TextFormat.PlainText)
        self.reason.setObjectName('chat-error-reason')
        self.reason.setWordWrap(True)
        self.tip = QLabel(tip or '可以重试这一次，或换一种问法。')
        self.tip.setObjectName('chat-error-tip')
        self.tip.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(self.reason)
        layout.addWidget(self.tip)
        row = QHBoxLayout()
        retry = self.retry_btn = QPushButton('重试')
        retry.setObjectName('chat-error-retry')
        retry.clicked.connect(self.retry_requested.emit)
        copy = QPushButton('复制错误信息')
        copy.setObjectName('chat-copy-btn')
        copy.clicked.connect(lambda: self.copy_requested.emit(self._reason))
        row.addWidget(retry, 0)
        row.addWidget(copy, 0)
        row.addStretch(1)
        layout.addLayout(row)

    def set_reason(self, reason: str, tip: str = '') -> None:
        self._reason = str(reason or '')
        self.reason.setText(self._reason)
        if tip:
            self.tip.setText(tip)


class MessageBubble(QWidget):
    resized = pyqtSignal()
    retry_requested = pyqtSignal()
    copy_error_requested = pyqtSignal(str)
    apply_sql_requested = pyqtSignal(str)
    run_sql_requested = pyqtSignal(str)
    link_clicked = pyqtSignal(str)
    artifact_open_requested = pyqtSignal(str)
    artifact_reveal_requested = pyqtSignal(str)
    artifact_preview_requested = pyqtSignal(str)
    artifact_diff_requested = pyqtSignal(str)
    rollback_requested = pyqtSignal(str)

    def __init__(self, message: dict, parent=None, *, sql_actions: bool = False):
        super().__init__(parent)
        self.setMinimumWidth(0)
        self.message = dict(message or {})
        self.message_id = str(self.message.get('id') or '')
        self.role = str(self.message.get('role') or 'assistant')
        self._viewport = 480
        from ui.chat_kit.view import format_chat_clock
        user = self.role == 'user'
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)
        clock = format_chat_clock(self.message.get('created_at'))
        self.meta = QLabel()
        self.meta.setTextFormat(Qt.TextFormat.PlainText)
        if user:
            self.meta.setObjectName('chat-user-meta')
            self.meta.setAlignment(Qt.AlignmentFlag.AlignRight)
            self.meta.setText(str(self.message.get('label') or clock))
        else:
            self.meta.setObjectName('chat-meta')
            label = str(self.message.get('label') or ('系统提示' if self.role == 'system' else 'AI 助手'))
            self._base_meta_text = f'{label} · {clock}' if clock else label
            self.meta.setText(self._base_meta_text)
            model = str(self.message.get('model') or self.message.get('config_name') or '')
            if model:
                self.meta.setToolTip(model)
        root.addWidget(self.meta)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.card = QFrame()
        self.card.setObjectName('chat-user-bubble' if user else 'chat-assistant-bubble')
        self.card.setProperty('failed', False)
        self.card.setSizePolicy(
            QSizePolicy.Policy.Maximum,
            QSizePolicy.Policy.Preferred,
        )
        box = QVBoxLayout(self.card)
        box.setContentsMargins(12, 8, 12, 6 if not user else 8)
        box.setSpacing(4 if not user else 6)
        self.thinking = ThinkingBlock()
        self._tools_host = QWidget()
        self._tools_host.setObjectName('chat-tools-host')
        self.tools = QVBoxLayout(self._tools_host)
        self.tools.setContentsMargins(0, 0, 0, 0)
        self.tools.setSpacing(3)
        self._tools_host.hide()
        self.markdown = MarkdownBody(sql_actions=sql_actions)
        self.markdown.content_changed.connect(self._sync_assistant_width)
        self.markdown.link_clicked.connect(self.link_clicked.emit)
        if sql_actions:
            self.markdown.apply_sql_requested.connect(self.apply_sql_requested.emit)
            self.markdown.run_sql_requested.connect(self.run_sql_requested.emit)
        self._artifacts_host = QFrame()
        self._artifacts_host.setObjectName('chat-artifacts-host')
        self._artifacts_layout = QVBoxLayout(self._artifacts_host)
        self._artifacts_layout.setContentsMargins(0, 4, 0, 2)
        self._artifacts_layout.setSpacing(4)
        self._artifacts_host.hide()
        self.phase = PhaseLine()
        self.stopped = QLabel('已停止')
        self.stopped.setObjectName('chat-stopped')
        self.stopped.hide()
        self.error_card = ErrorCard()
        self.error_card.hide()
        self.error_card.retry_requested.connect(self.retry_requested.emit)
        self.error_card.copy_requested.connect(self.copy_error_requested.emit)
        self.copy_btn = QPushButton('复制')
        self.copy_btn.setObjectName('chat-copy-btn')
        self.copy_btn.clicked.connect(self._copy_body)
        self.speed_label = QLabel('')
        self.speed_label.setObjectName('chat-speed-meta')
        self.speed_label.setTextFormat(Qt.TextFormat.PlainText)
        self.speed_label.setProperty('live', False)
        self.speed_label.hide()
        self._perf_stats = None
        self._rollback_run_id = ''
        self.rollback_btn = QPushButton('撤销本轮修改')
        self.rollback_btn.setObjectName('chat-rollback-btn')
        self.rollback_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.rollback_btn.clicked.connect(self._emit_rollback)
        self.rollback_btn.hide()
        if user:
            raw_attachments = self.message.get('attachments')
            self.attachment_strip = None
            has_attachments = isinstance(raw_attachments, list) and len(raw_attachments) > 0
            if has_attachments:
                from ui.chat_kit.attachments import MessageAttachmentStrip
                self.attachment_strip = MessageAttachmentStrip(
                    raw_attachments,
                    workspace_dir=str(self.message.get('workspace_dir') or ''),
                    on_dark_bubble=True,
                    parent=self.card,
                )
                box.addWidget(self.attachment_strip)
            if 'display_content' in self.message and self.message.get('display_content') is not None:
                visible_user_text = str(self.message.get('display_content') or '')
            else:
                visible_user_text = str(self.message.get('content') or '')
                if has_attachments and visible_user_text:
                    lines = visible_user_text.splitlines()
                    if lines and lines[-1].startswith('(已附加图片: [') and lines[-1].endswith('])'):
                        visible_user_text = '\n'.join(lines[:-1]).rstrip()
            self.user_text = QLabel(visible_user_text)
            self.user_text.setTextFormat(Qt.TextFormat.PlainText)
            self.user_text.setObjectName('chat-user-text')
            self.user_text.setWordWrap(True)
            self.user_text.setMinimumWidth(0)
            self.user_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            if has_attachments and not visible_user_text.strip():
                self.user_text.hide()
            box.addWidget(self.user_text)
            self.thinking.hide()
            self.copy_btn.hide()
            self.phase.hide()
        else:
            box.addWidget(self.thinking)
            box.addWidget(self._tools_host)
            box.addWidget(self.markdown)
            box.addWidget(self._artifacts_host)
            box.addWidget(self.phase)
            box.addWidget(self.stopped)
            box.addWidget(self.error_card)
            self._actions_host = QWidget()
            actions = QHBoxLayout(self._actions_host)
            actions.setContentsMargins(0, 2, 0, 0)
            actions.setSpacing(6)
            actions.addWidget(self.speed_label, 0)
            actions.addStretch(1)
            actions.addWidget(self.rollback_btn, 0)
            actions.addWidget(self.copy_btn, 0)
            box.addWidget(self._actions_host)
            self.markdown.set_markdown(str(self.message.get('content') or ''))
            status = str(self.message.get('status') or 'complete')
            if status == 'pending':
                self.copy_btn.hide()
                self._actions_host.hide()
            elif status == 'stopped':
                self.stopped.show()
            elif status == 'failed':
                self.show_error(str(self.message.get('content') or ''))
            if status in ('complete', 'stopped') and self.message.get('perf_stats'):
                self.set_perf_stats(
                    self.message.get('perf_stats'),
                    zh=(str(self.message.get('language') or 'zh') != 'en'),
                    live=False,
                )
        if user:
            row.addStretch(1)
            row.addWidget(self.card, 0)
        else:
            row.addWidget(self.card, 0)
            row.addStretch(1)
        root.addLayout(row)

    def set_target_lineage(self, target_label: str, *, stale: bool = False) -> None:
        """Tag an assistant bubble with its immutable target DB/scope and stale state."""
        if self.role == 'user':
            return
        base = getattr(self, '_base_meta_text', '') or self.meta.text()
        label = str(target_label or '').strip()
        if stale and label:
            self.meta.setText(f'{base} · [已切库: {label}]')
            self.meta.setToolTip(f'此回答生成于 {label}，与当前选中连接/范围不一致，禁止直接执行 SQL')
        elif label:
            self.meta.setText(f'{base} · {label}')
            self.meta.setToolTip(f'固定目标：{label}')
        else:
            self.meta.setText(base)
        self.card.setProperty('staleTarget', bool(stale))
        style = self.card.style()
        if style is not None:
            style.unpolish(self.card)
            style.polish(self.card)

    def _sync_user_width(self) -> None:
        if self.role != 'user':
            return
        eff_vp = max(320, int(self._viewport))
        max_card = max(200, min(int(eff_vp * 0.76), eff_vp - 24))
        max_text_w = max(140, max_card - 28)
        raw = self.user_text.text() or ''
        fm = self.user_text.fontMetrics()
        longest = max((fm.horizontalAdvance(line) for line in raw.splitlines()), default=0) + 8
        strip = getattr(self, 'attachment_strip', None)
        att_w = strip.preferred_content_width() if strip is not None else 0
        needed_inner = max(longest, att_w)
        if needed_inner <= max_text_w and '\n' not in raw and att_w == 0:
            self.user_text.setWordWrap(False)
            self.user_text.setMinimumWidth(0)
            self.user_text.setMaximumWidth(max_text_w)
            self.card.setMinimumWidth(0)
            self.card.setMaximumWidth(max_card)
        elif needed_inner <= max_text_w:
            self.user_text.setWordWrap(False)
            self.user_text.setFixedWidth(max(1, needed_inner))
            self.card.setFixedWidth(needed_inner + 24)
        else:
            self.user_text.setWordWrap(True)
            self.user_text.setFixedWidth(max_text_w)
            self.card.setFixedWidth(max_text_w + 24)
        self.card.updateGeometry()

    def _sync_assistant_width(self) -> None:
        if self.role == 'user' or getattr(self, '_syncing_width', False):
            return
        self._syncing_width = True
        try:
            eff_vp = max(320, int(self._viewport))
            max_card = max(220, min(int(eff_vp * 0.88), eff_vp - 16))
            full_mode = (
                self.markdown.has_code_blocks()
                or self.error_card.isVisible()
                or self.thinking.isVisible()
                or self._tools_host.isVisible()
                or self._artifacts_host.isVisible()
            )
            self.markdown.set_width(max(120, max_card - 24))
            if full_mode:
                target = max_card
            else:
                footer_min = 0
                if hasattr(self, 'speed_label') and not self.speed_label.isHidden() and self.speed_label.text():
                    footer_min = self.speed_label.fontMetrics().horizontalAdvance(self.speed_label.text()) + 96
                natural = max(self.markdown.natural_width() + 28, footer_min)
                target = max(140, min(max_card, natural))
            self.card.setFixedWidth(target)
            self.markdown.set_width(max(100, target - 24))
            self.card.updateGeometry()
        finally:
            self._syncing_width = False

    def set_viewport_width(self, width: int) -> None:
        width = max(240, int(width or 0))
        if width == self._viewport and getattr(self, '_width_ready', False):
            return
        self._width_ready = True
        self._viewport = width
        self.setMaximumWidth(self._viewport)
        if self.role == 'user':
            self._sync_user_width()
        else:
            self._sync_assistant_width()
        self.resized.emit()

    def add_tool(self, tool: str, target: str = '', state: str = 'running', seconds: float | None = 0,
                 call_id: str = '') -> ToolStepLine:
        self._tools_host.show()
        line = ToolStepLine(tool, target, state, seconds, call_id)
        self.tools.addWidget(line)
        self._sync_assistant_width()
        return line

    def set_artifacts(self, artifacts: list[dict], *, zh: bool = True) -> None:
        """Render clickable workspace artifact links produced in this assistant turn."""
        if self.role == 'user':
            return
        while self._artifacts_layout.count():
            item = self._artifacts_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        items = [a for a in (artifacts or []) if isinstance(a, dict) and str(a.get('path') or '').strip()]
        if not items:
            self._artifacts_host.hide()
            self._sync_assistant_width()
            return
        from PyQt6.QtCore import QSize
        from ui.file_icons import file_type_icon

        total_add = sum(int(a.get('added') or 0) for a in items)
        total_del = sum(int(a.get('removed') or 0) for a in items)
        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 2)
        head_row.setSpacing(6)
        header = QLabel(
            f'本轮文件变更 · {len(items)} 个文件' if zh else f'Turn file changes · {len(items)}'
        )
        header.setObjectName('field-hint')
        head_row.addWidget(header, 0)
        if total_add > 0:
            add_sum = QLabel(f'+{total_add}')
            add_sum.setStyleSheet('QLabel { color: #15803D; font-size: 11px; font-weight: 700; background: transparent; }')
            head_row.addWidget(add_sum, 0)
        if total_del > 0:
            del_sum = QLabel(f'-{total_del}')
            del_sum.setStyleSheet('QLabel { color: #BE123C; font-size: 11px; font-weight: 700; background: transparent; }')
            head_row.addWidget(del_sum, 0)
        head_row.addStretch(1)
        head_wrap = QWidget(self._artifacts_host)
        head_wrap.setLayout(head_row)
        self._artifacts_layout.addWidget(head_wrap)

        for art in items[:12]:
            rel_path = str(art.get('path') or '').strip()
            action = str(art.get('action') or '').strip()
            status_code = str(art.get('status') or '').strip().upper()
            added_n = int(art.get('added') or 0)
            removed_n = int(art.get('removed') or 0)
            exists = bool(art.get('exists', True))

            row_frame = QFrame(self._artifacts_host)
            row_frame.setObjectName('chat-artifact-row')
            row_frame.setStyleSheet(
                'QFrame#chat-artifact-row { background: #F7F5FD; border: 1px solid #E4DDF7; border-radius: 8px; }'
            )
            row_l = QHBoxLayout(row_frame)
            row_l.setContentsMargins(8, 4, 6, 4)
            row_l.setSpacing(6)

            ico_lbl = QLabel(row_frame)
            ico_lbl.setPixmap(file_type_icon(rel_path, is_dir=False).pixmap(QSize(15, 15)))
            ico_lbl.setFixedSize(16, 16)
            ico_lbl.setStyleSheet('background: transparent; border: none;')
            row_l.addWidget(ico_lbl, 0)

            if status_code in ('A', 'M', 'D'):
                st_fg, st_bg = (
                    ('#15803D', '#E6F9EC') if status_code == 'A'
                    else (('#BE123C', '#FFE8EC') if status_code == 'D' else ('#B45309', '#FEF3C7'))
                )
                st_lbl = QLabel(status_code, row_frame)
                st_lbl.setFixedSize(17, 17)
                st_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                st_lbl.setStyleSheet(
                    f'QLabel {{ background: {st_bg}; color: {st_fg}; border-radius: 4px; '
                    f'font-size: 10px; font-weight: 700; }}'
                )
                row_l.addWidget(st_lbl, 0)

            open_btn = QPushButton(rel_path)
            open_btn.setObjectName('chat-artifact-link')
            open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            open_btn.setFlat(True)
            open_btn.setStyleSheet(
                'QPushButton#chat-artifact-link { text-align: left; border: none; background: transparent; '
                'color: #4D3BBD; font-weight: 600; padding: 2px 2px; }'
                'QPushButton#chat-artifact-link:hover { text-decoration: underline; color: #37279A; }'
            )
            open_btn.setToolTip(
                ('点击打开文件：' if zh else 'Click to open: ') + rel_path
                if exists else
                ('文件当前不存在：' if zh else 'File not found: ') + rel_path
            )
            open_btn.setEnabled(exists)
            open_btn.clicked.connect(lambda _checked=False, p=rel_path: self.artifact_open_requested.emit(p))
            row_l.addWidget(open_btn, 1)

            if added_n > 0:
                a_lbl = QLabel(f'+{added_n}')
                a_lbl.setStyleSheet('QLabel { color: #15803D; font-size: 11px; font-weight: 700; background: transparent; }')
                row_l.addWidget(a_lbl, 0)
            if removed_n > 0:
                d_lbl = QLabel(f'-{removed_n}')
                d_lbl.setStyleSheet('QLabel { color: #BE123C; font-size: 11px; font-weight: 700; background: transparent; }')
                row_l.addWidget(d_lbl, 0)
            if action and not (added_n or removed_n):
                badge = QLabel(action)
                badge.setObjectName('field-hint')
                badge.setStyleSheet('QLabel { color: #6E6885; font-size: 11px; padding: 0 4px; }')
                row_l.addWidget(badge, 0)

            diff_btn = QPushButton('查看差异' if zh else 'Diff')
            diff_btn.setObjectName('chat-artifact-diff-btn')
            diff_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            diff_btn.setStyleSheet(
                'QPushButton#chat-artifact-diff-btn {'
                '  background: #EEE9FF; color: #503DBE; border: 1px solid #D4C8FA;'
                '  border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 600;'
                '}'
                'QPushButton#chat-artifact-diff-btn:hover {'
                '  background: #6C58D9; color: #FFFFFF; border-color: #6C58D9;'
                '}'
            )
            diff_btn.clicked.connect(lambda _checked=False, p=rel_path: self.artifact_diff_requested.emit(p))
            row_l.addWidget(diff_btn, 0)

            preview_btn = QPushButton('预览' if zh else 'Preview')
            preview_btn.setObjectName('chat-copy-btn')
            preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            preview_btn.setEnabled(exists)
            preview_btn.clicked.connect(lambda _checked=False, p=rel_path: self.artifact_preview_requested.emit(p))
            row_l.addWidget(preview_btn, 0)

            reveal_btn = QPushButton('定位' if zh else 'Locate')
            reveal_btn.setObjectName('chat-copy-btn')
            reveal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            reveal_btn.setEnabled(exists)
            reveal_btn.clicked.connect(lambda _checked=False, p=rel_path: self.artifact_reveal_requested.emit(p))
            row_l.addWidget(reveal_btn, 0)

            self._artifacts_layout.addWidget(row_frame)
        self._artifacts_host.show()
        self._sync_assistant_width()

    def append_stream_delta(self, delta: str) -> None:
        """Incrementally append plain streaming text without rebuilding the document."""
        if self.role == 'user' or not delta:
            return
        self.markdown.append_plain_delta(delta)

    def set_perf_stats(self, stats, *, zh: bool = True, live: bool = False) -> None:
        """Render live or final token-generation speed on the assistant bubble footer."""
        if self.role == 'user' or not hasattr(self, 'speed_label'):
            return
        from tools.agent_core.token_estimator import format_perf_stats, normalize_perf_stats

        clean = normalize_perf_stats(stats)
        badge, tip = format_perf_stats(clean, zh=zh, live=live)
        if not badge:
            self.speed_label.clear()
            self.speed_label.setToolTip('')
            self.speed_label.hide()
            if hasattr(self, '_actions_host'):
                show_actions = (not self.copy_btn.isHidden()) or (not self.rollback_btn.isHidden())
                self._actions_host.setVisible(show_actions)
            return
        self._perf_stats = clean
        self.message['perf_stats'] = clean
        prev_live = bool(self.speed_label.property('live'))
        self.speed_label.setText(badge)
        self.speed_label.setToolTip(tip)
        if prev_live != bool(live):
            self.speed_label.setProperty('live', bool(live))
            _polish(self.speed_label)
        was_hidden = self.speed_label.isHidden()
        self.speed_label.show()
        if hasattr(self, '_actions_host'):
            self._actions_host.show()
        need_grow = self.card.width() < (self.speed_label.fontMetrics().horizontalAdvance(badge) + 96)
        if was_hidden or not live or need_grow:
            self._sync_assistant_width()

    def set_rollback_run(self, run_id: str, *, zh: bool = True, file_count: int = 0) -> None:
        """Expose a lightweight run-level shadow-checkpoint rollback trigger on this bubble."""
        if self.role == 'user':
            return
        rid = str(run_id or '').strip()
        self._rollback_run_id = rid
        if not rid:
            self.rollback_btn.hide()
            return
        if zh:
            label = f'撤销本轮修改（{file_count} 个文件）' if file_count > 0 else '撤销本轮修改'
        else:
            label = f'Undo changes ({file_count} files)' if file_count > 0 else 'Undo changes'
        self.rollback_btn.setText(label)
        self.rollback_btn.setEnabled(True)
        self.rollback_btn.show()
        if hasattr(self, '_actions_host'):
            self._actions_host.show()

    def mark_rolled_back(self, *, zh: bool = True) -> None:
        self._rollback_run_id = ''
        self.rollback_btn.setText('已撤销修改' if zh else 'Reverted')
        self.rollback_btn.setEnabled(False)

    def mark_rollback_expired(self, *, zh: bool = True) -> None:
        self._rollback_run_id = ''
        self.rollback_btn.setText('备份已过期' if zh else 'Backup expired')
        self.rollback_btn.setEnabled(False)
        self.rollback_btn.hide()

    def _emit_rollback(self) -> None:
        if self._rollback_run_id:
            self.rollback_requested.emit(self._rollback_run_id)

    def show_error(self, reason: str, tip: str = '') -> None:
        self.thinking.hide()
        self.markdown.hide()
        self.phase.stop()
        self.stopped.hide()
        self.copy_btn.hide()
        if hasattr(self, 'speed_label'):
            self.speed_label.hide()
        if hasattr(self, '_actions_host'):
            self._actions_host.hide()
        self.error_card.set_reason(reason, tip)
        self.error_card.show()
        self.card.setProperty('failed', True)
        self._sync_assistant_width()
        _polish(self.card)

    def mark_complete(self, text: str) -> None:
        if text:
            self.markdown.set_markdown(text)
        self.markdown.show()
        self.error_card.hide()
        self.phase.stop()
        self.thinking.collapse()
        self.copy_btn.show()
        if hasattr(self, '_actions_host'):
            self._actions_host.show()
        self.card.setProperty('failed', False)
        self._sync_assistant_width()
        _polish(self.card)

    def mark_stopped(self) -> None:
        self.phase.stop()
        self.thinking.collapse()
        self.stopped.show()
        self.copy_btn.show()
        if hasattr(self, '_actions_host'):
            self._actions_host.show()
        self._sync_assistant_width()

    def visible_text(self) -> str:
        if self.role == 'user':
            return self.user_text.text()
        return self.markdown.source()

    def _copy_body(self) -> None:
        QApplication.clipboard().setText(self.visible_text())
        QToolTip.showText(QCursor.pos(), '已复制')


def _duration(seconds: float) -> str:
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0.0:
        return '<0.1 秒'
    if value < 0.1:
        return '<0.1 秒'
    if value.is_integer():
        return f'{int(value)} 秒'
    return f'{value:.1f} 秒'
