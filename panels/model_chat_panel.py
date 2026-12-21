# -*- coding: utf-8 -*-
"""模型对话：网页式多轮聊天，用于验证内网模型配置。纯聊天交互。

只保留：模型 / 会话 / 消息 / 附件 / composer。
"""

from __future__ import annotations

import base64
import mimetypes
import os
import uuid

from PyQt6.QtCore import QRect, QRectF, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QMenu, QPushButton, QSplitter, QStyle, QStyledItemDelegate, QToolTip, QVBoxLayout, QWidget,
)

from config import load_settings, save_settings
from tools import harness_project
from tools.agent_core.contracts import CancellationToken
from tools.intranet_llm import list_enabled_items, ping_model
from tools.model_chat_store import (
    ChatContextTooLargeError, MAX_CONTEXT_CHARS, MAX_TEXT_ATTACHMENT_CHARS,
    append_message, create_session, delete_session, format_truncated_text_attachment,
    load_index, load_session, rename_session, search_sessions, trim_messages_for_request,
    update_message,
)
from tools.sql_guard import redact_error
from ui.confirm_dialog import confirm_action, show_error, show_warning
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry
from ui.motion import play_dialog_enter
from ui.field_metrics import size_line, size_pick_combo
from ui.page_chrome import make_empty_state, make_page_header, make_page_toolbar
from ui.chat_kit import ChatController, ChatView, Composer, format_chat_clock
from ui.skill_manager_dialog import SkillManagerDialog
from ui.splitter_prefs import install_splitter_prefs

from tools.workbench.sandbox import (
    IMAGE_EXTENSIONS,
    MAX_VISION_ATTACHMENT_BYTES,
    MAX_VISION_ATTACHMENTS_PER_TURN,
    MAX_VISION_TOTAL_BYTES,
    MAX_VISION_WIRE_RAW_BYTES,
)
from tools.workbench.tools_media import _detect_image_mime, has_valid_image_signature

MAX_TEXT_FILE_SIZE = 5 * 1024 * 1024  # 5 MB（自动按上下文预算截断）
# MAX_TEXT_ATTACHMENT_CHARS imported from tools.model_chat_store (single source of truth)
MAX_IMAGE_FILE_SIZE = MAX_VISION_ATTACHMENT_BYTES        # 3 MB（推荐：均衡最稳）
MAX_IMAGE_ATTACHMENTS = MAX_VISION_ATTACHMENTS_PER_TURN  # 单轮最多 4 张
MAX_IMAGE_TOTAL_BYTES = MAX_VISION_TOTAL_BYTES           # 单轮图片合计 ≤ 10 MB
MAX_ATTACHMENTS = 5
CHAT_BUBBLE_RATIO = 0.72
CHAT_BUBBLE_RATIO_CAP = 0.78


def _vision_content(text: str, images: list[dict]) -> list[dict]:
    blocks = [{'type': 'text', 'text': text}] if text else []
    blocks.extend({'type': 'image_url', 'image_url': {'url': image['data_uri']}} for image in images)
    return blocks


def chat_bubble_max_width(viewport_width: int, *, ratio: float = CHAT_BUBBLE_RATIO) -> int:
    """内容驱动气泡上限：约 72% 视口，且不超过 78%，并保留左右边距。"""
    vw = max(1, int(viewport_width or 0))
    capped = min(CHAT_BUBBLE_RATIO_CAP, max(0.45, float(ratio)))
    return max(120, min(int(vw * capped), vw - 24))


class _SessionCardDelegate(QStyledItemDelegate):
    """为模型聊天会话列表绘制清晰的圆角卡片分隔、标题层级与模型/消息数徽章。"""

    def sizeHint(self, option, index):  # noqa: N802
        # 返回最小正宽度，让 QListView 按当前 viewport 宽度自适应铺满，
        # 避免 uniformItemSizes 缓存初始较宽尺寸导致卡片横向延伸并出现水平滚动条。
        return QSize(1, 58)

    def paint(self, painter: QPainter, option, index):  # noqa: N802
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect.adjusted(2, 2, -2, -2)
        view = option.widget
        if view is not None and hasattr(view, 'viewport'):
            viewport = view.viewport()
            if viewport is not None and viewport.width() > 0:
                max_right = viewport.width() - 7
                if rect.right() > max_right:
                    rect.setRight(max(rect.left() + 40, max_right))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        meta = index.data(Qt.ItemDataRole.UserRole + 1)
        if isinstance(meta, dict):
            title = str(meta.get('title') or '未命名会话')
            model = str(meta.get('model') or '')
            count = int(meta.get('count') or 0)
        else:
            raw = str(index.data(Qt.ItemDataRole.DisplayRole) or '')
            lines = raw.splitlines()
            title = lines[0] if lines else '未命名会话'
            model = lines[1] if len(lines) > 1 else ''
            count = 0

        if selected:
            bg = QColor('#EEE9FF')
            border = QColor('#7C66E8')
            title_color = QColor('#3E2CA8')
            sub_bg = QColor('#E2DAFF')
            sub_fg = QColor('#503DBE')
        elif hovered:
            bg = QColor('#F4F1FC')
            border = QColor('#D6CDF2')
            title_color = QColor('#262438')
            sub_bg = QColor('#EAE5F8')
            sub_fg = QColor('#5F5978')
        else:
            bg = QColor('#FAF9FD')
            border = QColor('#E8E4F2')
            title_color = QColor('#262438')
            sub_bg = QColor('#EFEBF8')
            sub_fg = QColor('#6B6682')

        card_path = QPainterPath()
        card_path.addRoundedRect(QRectF(rect), 10.0, 10.0)
        painter.fillPath(card_path, bg)
        painter.setPen(QPen(border, 1.2 if selected else 1.0))
        painter.drawPath(card_path)

        if selected:
            accent = QPainterPath()
            accent.addRoundedRect(QRectF(rect.left() + 1, rect.top() + 9, 3.0, max(12.0, rect.height() - 18.0)), 1.5, 1.5)
            painter.fillPath(accent, QColor('#6C58D9'))

        left_pad = 12 if selected else 10
        right_pad = 10
        inner_w = max(40, rect.width() - left_pad - right_pad)

        # 右上角消息数胶囊
        count_text = f'{count} 条' if count > 0 else '新会话'
        badge_font = QFont(option.font)
        badge_font.setPixelSize(10)
        badge_font.setWeight(QFont.Weight.DemiBold)
        bfm = QFontMetrics(badge_font)
        badge_w = bfm.horizontalAdvance(count_text) + 12
        badge_rect = QRect(rect.right() - right_pad - badge_w, rect.top() + 8, badge_w, 18)

        title_font = QFont(option.font)
        title_font.setPixelSize(12)
        title_font.setWeight(QFont.Weight.DemiBold if selected else QFont.Weight.Medium)
        tfm = QFontMetrics(title_font)
        title_max_w = max(24, inner_w - badge_w - 8)
        elided_title = tfm.elidedText(title, Qt.TextElideMode.ElideRight, title_max_w)
        painter.setFont(title_font)
        painter.setPen(title_color)
        painter.drawText(
            QRect(rect.left() + left_pad, rect.top() + 7, title_max_w, 20),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_title,
        )

        # 绘制消息数胶囊
        badge_path = QPainterPath()
        badge_path.addRoundedRect(QRectF(badge_rect), 6.0, 6.0)
        painter.fillPath(badge_path, sub_bg)
        painter.setFont(badge_font)
        painter.setPen(sub_fg)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, count_text)

        # 第二行：模型名胶囊
        if model:
            model_font = QFont(option.font)
            model_font.setPixelSize(11)
            mfm = QFontMetrics(model_font)
            elided_model = mfm.elidedText(model, Qt.TextElideMode.ElideRight, inner_w - 4)
            painter.setFont(model_font)
            painter.setPen(sub_fg)
            painter.drawText(
                QRect(rect.left() + left_pad, rect.top() + 30, inner_w, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_model,
            )
        painter.restore()


class _ChatWorker(QThread):
    completed = pyqtSignal(str)
    failed = pyqtSignal(str)
    ai_event = pyqtSignal(object)

    def __init__(self, messages, cfg, *, language: str = 'zh'):
        super().__init__()
        self.messages = messages
        self.cfg = cfg
        self.cancellation = CancellationToken()
        self._language = str(language or 'zh')
        self._tracker = None
        self.perf_stats: dict | None = None
        self.last_diagnostic = None

    def cancel(self):
        self.cancellation.cancel()

    def current_perf_stats(self) -> dict | None:
        if self.perf_stats is not None:
            return dict(self.perf_stats)
        tracker = self._tracker
        if tracker is not None:
            return tracker.snapshot(live=False)
        return None

    def run(self):
        import inspect
        import json
        import time

        from tools.agent_core.token_estimator import TokenSpeedTracker
        from tools.ai_events import AiEvent, ReasoningBuffer, make_phase
        from tools.intranet_llm import chat_completions, scrub_chat_messages

        # Thinking stays in this buffer and is never logged or saved.
        reasoning = ReasoningBuffer()
        announced_thinking = False
        tracker = TokenSpeedTracker()
        self._tracker = tracker
        tracker.begin_turn()
        usage_out: dict = {}
        last_perf_emit = 0.0
        try:
            self.ai_event.emit(make_phase('model_turn_reset'))

            def emit_live_perf() -> None:
                nonlocal last_perf_emit
                now = time.monotonic()
                if now - last_perf_emit < 0.2:
                    return
                if usage_out:
                    tracker.note_usage(usage_out)
                snap = tracker.snapshot(live=True)
                if snap is None:
                    return
                last_perf_emit = now
                self.ai_event.emit(AiEvent(
                    kind='perf_stats',
                    state=self._language,
                    text=json.dumps({**snap, 'live': True}, ensure_ascii=False),
                ))

            def on_delta(kind, text):
                nonlocal announced_thinking
                if self.cancellation.is_cancelled() or not text:
                    return
                if kind == 'reasoning':
                    reasoning.add(text)
                    tracker.note_delta(text, kind='reasoning')
                    if not announced_thinking:
                        announced_thinking = True
                        self.ai_event.emit(make_phase('thinking'))
                    self.ai_event.emit(AiEvent(kind='reasoning_delta', text=text))
                    emit_live_perf()
                    return
                if kind == 'text':
                    tracker.note_delta(text, kind='text')
                    self.ai_event.emit(AiEvent(kind='text_delta', text=text))
                    emit_live_perf()

            call_kwargs = dict(cfg=self.cfg, on_delta=on_delta, cancellation=self.cancellation)
            try:
                params = inspect.signature(chat_completions).parameters
                if 'usage_out' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    call_kwargs['usage_out'] = usage_out
            except (TypeError, ValueError):
                pass
            text = chat_completions(scrub_chat_messages(self.messages), **call_kwargs)
            if self.cancellation.is_cancelled():
                return
            final_stats = tracker.finish_turn(usage=usage_out, fallback_text=text)
            self.perf_stats = final_stats
            if final_stats is not None:
                self.ai_event.emit(AiEvent(
                    kind='perf_stats',
                    state=self._language,
                    text=json.dumps(final_stats, ensure_ascii=False),
                ))
            self.ai_event.emit(AiEvent(kind='finished', text=text))
            self.completed.emit(text)
        except Exception as exc:
            if self.cancellation.is_cancelled():
                return
            from tools.llm_health import classify_llm_error
            self.last_diagnostic = getattr(exc, 'diagnostic', None) or classify_llm_error(exc=exc, message=str(exc))
            message = redact_error(str(exc))
            self.ai_event.emit(AiEvent(kind='failed', text=message))
            self.failed.emit(message)


class _PingWorker(QThread):
    completed = pyqtSignal(object)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg

    def run(self):
        self.completed.emit(ping_model(self.cfg))


class ModelChatPanel(QWidget):
    open_model_settings = pyqtSignal(str)

    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        self._worker = None
        self._stale_workers: list[_ChatWorker] = []
        self._ping_worker = None
        self._stale_ping_workers: list[_PingWorker] = []
        self._closing = False
        self._live_answer = ''
        self._pending_body = None
        self._session = None
        self._pending_id = ''
        self._is_running = False
        self._stop_requested = False
        self._text_attachments: list[dict] = []
        self._image_attachments: list[dict] = []
        self._retry_image_input: tuple[str, str, list[dict]] | None = None
        self._text_drafts: dict[str, str] = {}
        self._setup_ui()
        self.set_language(language)
        self._reload_models()
        self._reload_sessions()
        self._maybe_show_banner()

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        header, self.page_title, self.page_subtitle = make_page_header(
            '模型对话',
            '连续对话并验证内网模型配置',
            'chat',
        )
        # 模块 Tab 已显示“模型聊天”，页内不再重复标题
        header.hide()
        root.addWidget(header)

        self.banner = QFrame()
        self.banner.setObjectName('chat-risk-banner')
        banner_l = QHBoxLayout(self.banner)
        banner_l.setContentsMargins(12, 8, 12, 8)
        self.banner_text = QLabel()
        self.banner_text.setWordWrap(True)
        self.banner_close = QPushButton()
        apply_button(self.banner_close, 'ghost', compact=True)
        self.banner_close.clicked.connect(self._dismiss_banner)
        banner_l.addWidget(self.banner_text, 1)
        banner_l.addWidget(self.banner_close)
        root.addWidget(self.banner)
        # 风险提示不再单独占一行：并入输入框下方的提示文字
        self.banner.setProperty('mergedIntoComposer', True)

        # 去掉冗余顶部整行：模型选择与连通性状态点移入输入框底栏，Skill 管理收进 + 菜单
        self.model_combo = QComboBox(self)
        self.model_combo.hide()
        size_pick_combo(self.model_combo)
        self.model_combo.setMinimumWidth(136)
        self.model_combo.setMaximumWidth(230)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.ping_btn = QPushButton()
        apply_button(self.ping_btn, 'ghost', compact=True)
        self.ping_btn.setObjectName('model-ping-btn')
        self.ping_btn.setProperty('pingState', 'idle')
        self.ping_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ping_btn.clicked.connect(self._ping_current)
        # 保留兼容引用（隐藏）
        self.skill_btn = QPushButton(self)
        apply_button(self.skill_btn, 'ghost', compact=True)
        self.skill_btn.setObjectName('model-skill-btn')
        self.skill_btn.clicked.connect(self._open_skill_manager)
        self.skill_btn.hide()
        self.ping_status = QLabel(self)
        self.ping_status.setObjectName('field-hint')
        self.ping_status.setWordWrap(True)
        self.ping_status.hide()

        # 聊天主内容区（左右 split）
        split = QSplitter(Qt.Orientation.Horizontal)
        left = QFrame()
        left.setObjectName('chat-session-card')
        left.setMinimumWidth(210)
        left.setMaximumWidth(340)
        split.setHandleWidth(16)
        split.setProperty('prismGutter', True)
        self.session_card = left
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(12, 12, 12, 12)
        search_row = QHBoxLayout()
        self.search = QLineEdit()
        size_line(self.search, 'std')
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._reload_sessions)
        self.search.textChanged.connect(lambda *_: self._search_timer.start())
        self.new_btn = QPushButton()
        apply_button(self.new_btn, 'secondary', compact=True)
        self.new_btn.clicked.connect(self._new_session)
        search_row.addWidget(self.search, 1)
        left_l.addWidget(self.new_btn)
        left_l.addLayout(search_row)
        self.session_list = QListWidget()
        self.session_list.setObjectName('chat-session-list')
        self.session_list.setSpacing(4)
        self.session_list.setUniformItemSizes(True)
        self.session_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.session_list.setMouseTracking(True)
        self.session_list.setItemDelegate(_SessionCardDelegate(self.session_list))
        self.session_list.currentItemChanged.connect(self._on_session_changed)
        # 重命名/删除收进右键菜单，列表下方不再常驻两个按钮
        self.session_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.session_list.customContextMenuRequested.connect(self._show_session_menu)
        left_l.addWidget(self.session_list, 1)
        sess_btns = QHBoxLayout()
        self.rename_btn = QPushButton()
        apply_button(self.rename_btn, 'ghost', compact=True)
        self.rename_btn.clicked.connect(self._rename_session)
        self.delete_btn = QPushButton()
        apply_button(self.delete_btn, 'ghost', compact=True)
        self.delete_btn.clicked.connect(self._delete_session)
        sess_btns.addWidget(self.rename_btn)
        sess_btns.addWidget(self.delete_btn)
        left_l.addLayout(sess_btns)
        self.rename_btn.hide()
        self.delete_btn.hide()
        split.addWidget(left)

        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(10)

        top_chat_widget = QWidget()
        self._top_chat_widget = top_chat_widget
        top_chat_l = QVBoxLayout(top_chat_widget)
        top_chat_l.setContentsMargins(0, 0, 0, 0)
        top_chat_l.setSpacing(4)

        self.chat = ChatView()
        self.scroll = self.chat
        self.controller = ChatController(self.chat, self)
        top_chat_l.addWidget(self.chat, 1)

        self.empty = make_empty_state('还没有对话', '新建会话后即可向已启用的内网模型发消息')
        top_chat_l.addWidget(self.empty, 1)
        self.chat.hide()
        self.trim_hint = QLabel()
        self.trim_hint.setObjectName('field-hint')
        self.trim_hint.hide()
        top_chat_l.addWidget(self.trim_hint)

        right_l.addWidget(top_chat_widget, 1)

        from ui.llm_status_banner import LlmStatusBanner
        self.llm_banner = LlmStatusBanner(right, language=self.language)
        self.llm_banner.open_settings_requested.connect(self._request_open_model_settings)
        self.llm_banner.switch_model_requested.connect(self._switch_to_fallback_model)
        self.llm_banner.retry_requested.connect(self._ping_current)
        self.llm_banner.import_requested.connect(self._import_connections_from_banner)
        right_l.addWidget(self.llm_banner, 0)

        from ui.chat_kit.composer import ModelPillButton
        from ui.chat_kit.context_meter import ContextWindowPillButton
        self.composer = Composer()
        self.composer_card = self.composer
        self.input = self.composer.input
        self.attachment_bar = self.composer.attachment_bar
        self.attachment_strip = self.composer.attachment_strip
        self.composer.attachment_remove_requested.connect(self._remove_attachment)
        self.send_hint = self.composer.send_hint
        self.add_attachment_btn = self.composer.add_attachment_btn
        self.add_file_action = self.composer.add_file_action
        self.add_img_action = self.composer.add_img_action
        self.clear_attach_action = self.composer.clear_attach_action
        self.retry_btn = self.composer.retry_btn
        self.send_btn = self.composer.send_btn
        self.add_file_action.triggered.connect(self._pick_text_file)
        self.add_img_action.triggered.connect(self._pick_image_file)
        self.clear_attach_action.triggered.connect(self._clear_attachments)
        self.composer.menu.addSeparator()
        self.skill_action = self.composer.menu.addAction('Skill 管理…', self._open_skill_manager)
        self.ping_btn.hide()
        self.model_pill = ModelPillButton(
            self.model_combo,
            self.composer,
            extra_menu_builder=self._populate_model_popup_extras,
        )
        self.composer.insert_footer_widget(1, self.model_pill, 0)
        self.context_meter_btn = ContextWindowPillButton(self.composer, language=self.language)
        self.composer.insert_footer_widget(3, self.context_meter_btn, 0)
        self.composer.send_requested.connect(self._on_action_clicked)
        self.composer.stop_requested.connect(self._stop)
        self.composer.regenerate_requested.connect(self._regenerate)
        self.composer.images_pasted.connect(self._on_images_pasted)
        self.composer.files_dropped.connect(self._on_files_dropped)
        self.input.textChanged.connect(self._on_draft_changed)
        right_l.addWidget(self.composer, 0)
        self.chat_vsplit = None
        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        self.chat_splitter = split
        install_splitter_prefs(
            split,
            defaults=[268, 900],
            defaults_for_extent=lambda extent: [268, max(420, extent - 268)],
            page_id='model-chat',
            tab_id='main-v2',
            min_sizes=[210, 420],
            accessible_name='模型对话左右分隔',
        )
        root.addWidget(split, 1)

    def _populate_model_popup_extras(self, menu: QMenu):
        menu.addSeparator()
        zh = self.language == 'zh'
        ping_act = menu.addAction('⚡ 测试当前模型连通性' if zh else '⚡ Test model connectivity')
        ping_act.setEnabled(self.model_combo.count() > 0 and not self._is_ping_running())
        ping_act.triggered.connect(self._ping_current)
        settings_act = menu.addAction('⚙ 前往模型设置…' if zh else '⚙ Model settings…')
        settings_act.triggered.connect(self._request_open_model_settings)

    def _request_open_model_settings(self):
        model = self._current_model() or {}
        self.open_model_settings.emit(str(model.get('id') or ''))

    def _switch_to_fallback_model(self, model_id: str):
        from ui.llm_status_banner import switch_to_fallback_model
        switch_to_fallback_model(self, model_id)

    def _import_connections_from_banner(self):
        from ui.llm_status_banner import import_models_from_banner
        import_models_from_banner(self)

    def refresh_llm_health_banner(self, *, explicit_diagnostic=None):
        banner = getattr(self, 'llm_banner', None)
        if banner is None:
            return
        from tools.intranet_llm import load_model_catalog
        from tools.llm_health import get_model_health, list_healthy_fallbacks

        model = self._current_model()
        if model is None:
            catalog = load_model_catalog() or {}
            has_disabled = bool(catalog.get('items'))
            banner.show_no_model(has_disabled_profiles=has_disabled)
            return

        diag = explicit_diagnostic
        if diag is None:
            entry = get_model_health(model)
            if entry is not None and entry.status == 'down' and entry.last_error is not None:
                diag = entry.last_error
        if diag is None:
            banner.clear_banner()
            return

        enabled_models = [
            self.model_combo.itemData(i)
            for i in range(self.model_combo.count())
            if isinstance(self.model_combo.itemData(i), dict)
        ]
        fallbacks = list_healthy_fallbacks(model, enabled_models)
        label = str(model.get('name') or model.get('model') or '').strip()
        banner.show_outage(
            diag,
            model_label=label,
            fallback_model=(fallbacks[0] if fallbacks else None),
        )

    def _is_ping_running(self) -> bool:
        worker = getattr(self, '_ping_worker', None)
        if worker is not None:
            try:
                if worker.isRunning():
                    return True
            except RuntimeError:
                self._ping_worker = None
        return any(w.isRunning() for w in list(getattr(self, '_stale_ping_workers', ())))

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        self.page_title.setText('模型对话' if zh else 'Model Chat')
        self.page_subtitle.setText('连续对话并验证内网模型配置' if zh else 'Multi-turn chat & intranet model verification')
        self.ping_btn.setText('○ 测连通' if zh else '○ Ping')
        self.ping_btn.setToolTip('点击测试当前模型连通性' if zh else 'Click to test selected model connectivity')
        self.skill_btn.setText('skill 管理' if zh else 'Skills')
        if hasattr(self, 'skill_action'):
            self.skill_action.setText('Skill 管理…' if zh else 'Manage skills…')
        self.model_combo.setPlaceholderText('未配置模型' if zh else 'No model')
        if hasattr(self, 'model_pill'):
            self.model_pill.sync()
        self.new_btn.setText('新建会话' if zh else 'New session')
        self.rename_btn.setText('重命名' if zh else 'Rename')
        self.delete_btn.setText('删除' if zh else 'Delete')
        self.search.setPlaceholderText('搜索会话标题/内容' if zh else 'Search sessions')
        self.composer.set_language(language)
        self.banner_text.setText('内网模型响应仅供参考，请勿用于非授权环境' if zh else 'Intranet model output is for reference only.')
        self.banner_close.setText('我知道了' if zh else 'Dismiss')
        self.empty.findChild(QLabel).setText('还没有对话' if zh else 'No conversation yet')
        if hasattr(self, 'llm_banner'):
            self.llm_banner.set_language(language)
        if hasattr(self, 'context_meter_btn'):
            self.context_meter_btn.set_language(language)
            self._refresh_context_meter()
        self._sync_trim_hint()
        self._sync_running_state()

    def _sync_running_state(self):
        zh = self.language == 'zh'
        if self._stop_requested:
            self.composer.set_running(True, stopping=True)
            if not zh:
                self.send_btn.setText('Stopping…')
            self.retry_btn.setEnabled(False)
        elif self._is_running:
            self.composer.set_running(True)
            if not zh:
                self.send_btn.setText('Stop')
            self.retry_btn.setEnabled(False)
        else:
            self.composer.set_running(False)
            if not zh:
                self.send_btn.setText('Send')
            self.retry_btn.setEnabled(self._session is not None)
            self._sync_send_enabled()

    def _on_action_clicked(self):
        if self._is_running:
            self._stop()
        else:
            self._send()

    def _pick_text_file(self):
        zh = self.language == 'zh'
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        from ui.file_dialog import get_open_file_names
        start = get_dialog_start_dir('model_chat_attachment')
        paths, _ = get_open_file_names(
            self,
            '选择文档或文本文件' if zh else 'Pick documents or text files',
            start,
            (
                '文档与文本 (*.txt *.sql *.py *.json *.md *.csv *.log *.yaml *.yml *.xml *.sh *.conf *.env *.xlsx *.xlsm *.xls *.docx *.doc *.pptx *.pdf);;所有文件 (*.*)'
                if zh else
                'Documents & Text (*.txt *.sql *.py *.json *.md *.csv *.log *.yaml *.yml *.xml *.sh *.conf *.env *.xlsx *.xlsm *.xls *.docx *.doc *.pptx *.pdf);;All Files (*)'
            ),
            language=self.language,
        )
        if not paths:
            return
        remember_dialog_path('model_chat_attachment', paths[0])
        self._add_text_file_paths(paths)

    def _add_text_file_paths(self, paths: list[str]) -> bool:
        zh = self.language == 'zh'
        from tools.document_reader import MAX_DOCUMENT_FILE_SIZE, is_document_file, read_document_file
        added = False
        for p in paths:
            if len(self._text_attachments) >= MAX_ATTACHMENTS:
                show_warning(self, '附件数量超限', f'最多添加 {MAX_ATTACHMENTS} 个文档/文本附件。')
                break
            try:
                fname = os.path.basename(p)
                if is_document_file(p):
                    doc = read_document_file(p, max_file_size=MAX_DOCUMENT_FILE_SIZE, max_chars=MAX_TEXT_ATTACHMENT_CHARS)
                    if not doc.get('ok'):
                        show_warning(
                            self,
                            '无法添加文档附件' if zh else 'Cannot attach document',
                            str(doc.get('error') or f'无法读取文档「{fname}」'),
                        )
                        continue
                    doc_content = str(doc.get('content') or '')
                    self._text_attachments.append({
                        'name': fname,
                        'path': p,
                        'size': os.path.getsize(p),
                        'content': doc_content,
                    })
                    added = True
                    continue
                sz = os.path.getsize(p)
                if sz > MAX_TEXT_FILE_SIZE:
                    limit_label = (
                        f'{MAX_TEXT_FILE_SIZE // (1024 * 1024)} MB'
                        if MAX_TEXT_FILE_SIZE >= 1024 * 1024
                        else f'{MAX_TEXT_FILE_SIZE // 1024} KB'
                    )
                    show_warning(self, '文件过大', f'文件「{fname}」超过 {limit_label} 限制。')
                    continue
                with open(p, 'rb') as f:
                    raw_bytes = f.read()
                from tools.text_file_codec import decode_text_bytes
                res = decode_text_bytes(raw_bytes, filename=fname, max_size=MAX_TEXT_FILE_SIZE)
                if not res.get('ok') or res.get('binary'):
                    show_warning(
                        self,
                        '无法添加附件' if zh else 'Cannot attach file',
                        f'文件「{fname}」不是可安全识别的文本或受支持文档（支持 Excel/Word/SQL/文本），未加入模型上下文。' if zh else
                        f'File "{fname}" is not supported text or Office document and was not attached.',
                    )
                    continue
                content_text, _clipped = format_truncated_text_attachment(
                    fname, str(res.get('text', '') or ''), max_chars=MAX_TEXT_ATTACHMENT_CHARS,
                )
                self._text_attachments.append({
                    'name': fname,
                    'path': p,
                    'size': sz,
                    'content': content_text,
                })
                added = True
            except Exception as exc:
                show_warning(self, '读取失败' if zh else 'Read failed', str(exc))
        if added:
            self._refresh_attachment_bar()
        return added

    def _add_image_paths(self, paths: list[str]) -> bool:
        zh = self.language == 'zh'
        model = self._current_model()
        if not model or not bool(model.get('supports_vision', False)):
            show_warning(
                self,
                '当前模型未开启视觉能力' if zh else 'Vision not supported',
                '当前选中的内网模型未配置或不支持图片识别能力。' if zh else 'The selected model does not support image input.',
            )
            return False
        max_mb = MAX_IMAGE_FILE_SIZE // (1024 * 1024)
        max_total_mb = MAX_IMAGE_TOTAL_BYTES // (1024 * 1024)
        existing_keys = {
            os.path.normcase(os.path.realpath(str(item.get('path') or '')))
            for item in self._image_attachments
            if item.get('path')
        }
        total_bytes = sum(int(item.get('size') or 0) for item in self._image_attachments)
        added = False
        for p in paths:
            if len(self._image_attachments) >= MAX_IMAGE_ATTACHMENTS:
                show_warning(
                    self,
                    '图片数量已达上限' if zh else 'Image limit reached',
                    f'单轮最多附带 {MAX_IMAGE_ATTACHMENTS} 张图片。' if zh else f'Up to {MAX_IMAGE_ATTACHMENTS} images per turn.',
                )
                break
            try:
                resolved = os.path.realpath(p)
                key = os.path.normcase(resolved)
                if key in existing_keys:
                    continue
                fname = os.path.basename(resolved)
                ext = os.path.splitext(resolved)[1].lower()
                if ext not in IMAGE_EXTENSIONS:
                    show_warning(
                        self,
                        '不支持的图片格式' if zh else 'Unsupported image format',
                        f'文件「{fname}」不是受支持的图片格式（PNG/JPG/WebP/GIF/BMP）。'
                        if zh else f'File "{fname}" is not a supported image format.',
                    )
                    continue
                sz = os.path.getsize(resolved)
                if sz <= 0 or sz > MAX_IMAGE_FILE_SIZE:
                    show_warning(
                        self,
                        '图片体积超限' if zh else 'Image too large',
                        f'图片「{fname}」超过单张 {max_mb} MB 上限，已跳过。'
                        if zh else f'Image "{fname}" exceeds the {max_mb} MB limit.',
                    )
                    continue
                if total_bytes + sz > MAX_IMAGE_TOTAL_BYTES:
                    show_warning(
                        self,
                        '单轮图片总大小超限' if zh else 'Total image size limit',
                        f'单轮图片总大小不能超过 {max_total_mb} MB，已跳过「{fname}」。'
                        if zh else f'Total images per turn cannot exceed {max_total_mb} MB; skipped "{fname}".',
                    )
                    continue
                with open(resolved, 'rb') as f:
                    raw = f.read(MAX_IMAGE_FILE_SIZE + 1)
                if len(raw) > MAX_IMAGE_FILE_SIZE:
                    show_warning(self, '图片体积超限', f'图片「{fname}」超过单张 {max_mb} MB 上限，已跳过。')
                    continue
                if not has_valid_image_signature(raw):
                    show_warning(
                        self,
                        '图片格式无效' if zh else 'Invalid image file',
                        f'文件「{fname}」不是有效的 PNG/JPG/WebP/GIF/BMP 图片，已跳过。'
                        if zh else f'File "{fname}" is not a valid PNG/JPG/WebP/GIF/BMP image.',
                    )
                    continue
                mime = _detect_image_mime(ext, raw)
                if mime == 'application/octet-stream':
                    mime = mimetypes.guess_type(resolved)[0] or 'image/png'
                b64 = base64.b64encode(raw).decode('ascii')
                data_uri = f'data:{mime};base64,{b64}'
                self._image_attachments.append({
                    'name': fname,
                    'path': resolved,
                    'size': len(raw),
                    'data_uri': data_uri,
                    'mime': mime,
                    'est_tokens': 512,
                })
                existing_keys.add(key)
                total_bytes += len(raw)
                added = True
            except Exception as exc:
                show_warning(self, '读取失败' if zh else 'Read failed', str(exc))
        if added:
            self._refresh_attachment_bar()
        return added

    def _on_images_pasted(self, images: list):
        if self._worker is not None and self._worker.isRunning():
            return
        zh = self.language == 'zh'
        model = self._current_model()
        if not model or not bool(model.get('supports_vision', False)):
            show_warning(
                self,
                '当前模型未开启视觉能力' if zh else 'Vision not supported',
                '当前选中的内网模型未配置或不支持图片识别能力。' if zh else 'The selected model does not support image input.',
            )
            return
        if len(self._image_attachments) >= MAX_IMAGE_ATTACHMENTS:
            show_warning(
                self,
                '图片数量已达上限' if zh else 'Image limit reached',
                f'单轮最多附带 {MAX_IMAGE_ATTACHMENTS} 张图片。' if zh else f'Up to {MAX_IMAGE_ATTACHMENTS} images per turn.',
            )
            return
        import config
        from ui.chat_kit.attachments import save_pasted_image
        paste_dir = os.path.join(config.MODEL_CHAT_DIR, 'pasted_images')
        for img in images:
            if len(self._image_attachments) >= MAX_IMAGE_ATTACHMENTS:
                break
            saved = save_pasted_image(img, paste_dir, max_bytes=MAX_IMAGE_FILE_SIZE)
            if not saved.get('ok'):
                show_warning(self, '粘贴截图失败' if zh else 'Paste screenshot failed', str(saved.get('error') or ''))
                continue
            saved_path = str(saved.get('path') or '')
            if saved_path and not self._add_image_paths([saved_path]):
                try:
                    os.remove(saved_path)
                except OSError:
                    pass

    def _on_files_dropped(self, paths: list):
        if self._worker is not None and self._worker.isRunning():
            return
        img_paths = [p for p in paths if os.path.splitext(p)[1].lower() in IMAGE_EXTENSIONS]
        other_paths = [p for p in paths if os.path.splitext(p)[1].lower() not in IMAGE_EXTENSIONS]
        if img_paths:
            self._add_image_paths(img_paths)
        if other_paths:
            self._add_text_file_paths(other_paths)

    def _pick_image_file(self):
        zh = self.language == 'zh'
        model = self._current_model()
        if not model or not bool(model.get('supports_vision', False)):
            show_warning(
                self,
                '当前模型未开启视觉能力' if zh else 'Vision not supported',
                '当前选中的内网模型未配置或不支持图片识别能力。' if zh else 'The selected model does not support image input.',
            )
            return
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        from ui.file_dialog import get_open_file_names
        start = get_dialog_start_dir('model_chat_image')
        paths, _ = get_open_file_names(
            self,
            '选择图片（最多 4 张 · 单张 ≤3MB）' if zh else 'Pick images (max 4, ≤3MB each)',
            start,
            '图片文件 (*.png *.jpg *.jpeg *.webp *.gif *.bmp)' if zh else 'Image Files (*.png *.jpg *.jpeg *.webp *.gif *.bmp)',
            language=self.language,
        )
        if not paths:
            return
        remember_dialog_path('model_chat_image', paths[0])
        self._add_image_paths(paths)

    def _remove_attachment(self, kind: str, index: int):
        if kind == 'image' and 0 <= index < len(self._image_attachments):
            self._image_attachments.pop(index)
        elif kind == 'file' and 0 <= index < len(self._text_attachments):
            self._text_attachments.pop(index)
        self._refresh_attachment_bar()

    def _clear_attachments(self):
        self._text_attachments.clear()
        self._image_attachments.clear()
        self._refresh_attachment_bar()

    def _on_draft_changed(self):
        self._sync_send_enabled()
        self._refresh_context_meter()

    def _refresh_context_meter(self):
        meter = getattr(self, 'context_meter_btn', None)
        if meter is None:
            return
        try:
            from tools.agent_core.token_estimator import (
                WeightedCharTokenEstimator,
                infer_context_window_tokens,
            )
            from tools.model_chat_store import SYSTEM_PROMPT
            from ui.chat_kit.context_meter import ContextUsageSnapshot

            cfg = self._current_model() or {}
            win, explicit = infer_context_window_tokens(
                str(cfg.get('model') or ''),
                cfg.get('context_window_tokens', cfg.get('max_context_tokens', 0)),
            )
            est = WeightedCharTokenEstimator()
            instr_tokens = est.estimate_text(SYSTEM_PROMPT)
            msgs = list((self._session or {}).get('messages') or [])
            conv_tokens = sum(
                est.estimate_message(m)
                for m in msgs
                if isinstance(m, dict) and str(m.get('status') or '') not in ('pending', 'failed')
            )
            draft = self.input.toPlainText().strip() if hasattr(self, 'input') else ''
            if draft:
                conv_tokens += est.estimate_text(draft)
            for att in self._text_attachments:
                conv_tokens += est.estimate_text(str(att.get('content') or ''))
            if self._image_attachments:
                conv_tokens += 512 * len(self._image_attachments)

            meter.set_usage(ContextUsageSnapshot(
                instructions_tokens=instr_tokens,
                conversation_tokens=conv_tokens,
                context_window_tokens=win,
                calibrated=False,
                compacted=bool(getattr(self, 'trim_hint', None) and self.trim_hint.isVisible()),
                messages_dropped=0,
                window_explicit=explicit,
                status='ready',
            ))
        except Exception:
            pass

    def _refresh_attachment_bar(self):
        from tools.agent_core.token_estimator import WeightedCharTokenEstimator, format_token_count
        est = WeightedCharTokenEstimator()
        file_cards = []
        for f in self._text_attachments:
            tok = est.estimate_text(str(f.get('content') or ''))
            f['est_tokens'] = tok
            file_cards.append({
                'kind': 'file',
                'name': f['name'],
                'path': f.get('path', ''),
                'size': f.get('size', 0),
                'est_tokens': tok,
                'badge': f'~{format_token_count(tok)} tok',
            })
        img_cards = []
        for img in self._image_attachments:
            img_cards.append({
                'kind': 'image',
                'name': img['name'],
                'path': img.get('path', ''),
                'data_uri': img.get('data_uri', ''),
                'size': img.get('size', 0),
                'est_tokens': int(img.get('est_tokens') or 512),
            })
        if hasattr(self, 'attachment_strip'):
            self.attachment_strip.set_attachments(file_cards, img_cards)
        items = [f'📄 {f["name"]}' for f in self._text_attachments] + [f'🖼️ {img["name"]}' for img in self._image_attachments]
        self.attachment_bar.setText(('已附加：' + ' · '.join(items)) if items else '')
        self.attachment_bar.hide()
        self._sync_send_enabled()
        self._refresh_context_meter()

    def _reload_models(self):
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        items = list_enabled_items()
        for it in items:
            self.model_combo.addItem(f"{it.get('name') or ''} ({it.get('model') or ''})", it)
        settings = load_settings()
        last_id = settings.get('model_chat_last_model_id')
        if last_id:
            for idx in range(self.model_combo.count()):
                data = self.model_combo.itemData(idx)
                if isinstance(data, dict) and data.get('id') == last_id:
                    self.model_combo.setCurrentIndex(idx)
                    break
        self.model_combo.blockSignals(False)
        if hasattr(self, 'model_pill'):
            self.model_pill.sync()
        self.refresh_llm_health_banner()
        self._sync_send_enabled()
        self._refresh_context_meter()

    def _current_model(self) -> dict | None:
        data = self.model_combo.currentData()
        return data if isinstance(data, dict) else None

    def _on_model_changed(self):
        model = self._current_model()
        if model:
            settings = load_settings()
            settings['model_chat_last_model_id'] = str(model.get('id') or '')
            save_settings(settings)
        self.refresh_llm_health_banner()
        self._sync_send_enabled()
        self._refresh_context_meter()

    def _sync_send_enabled(self):
        has_model = self._current_model() is not None
        has_content = bool(self.input.toPlainText().strip()) or bool(self._text_attachments) or bool(self._image_attachments)
        if not self._is_running and not self._stop_requested:
            self.send_btn.setEnabled(has_model and has_content)

    def _show_session_menu(self, point):
        item = self.session_list.itemAt(point)
        if item is None:
            return
        self.session_list.setCurrentItem(item)
        zh = self.language == 'zh'
        menu = QMenu(self)
        menu.addAction('重命名' if zh else 'Rename', self._rename_session)
        menu.addSeparator()
        menu.addAction('删除' if zh else 'Delete', self._delete_session)
        menu.exec(self.session_list.viewport().mapToGlobal(point))

    def _dismiss_banner(self):
        self.banner.hide()
        settings = load_settings()
        settings['model_chat_banner_dismissed'] = True
        save_settings(settings)

    def _maybe_show_banner(self):
        settings = load_settings()
        self.banner.setVisible(False)  # 提示已并入输入框下方提示行

    def _reload_sessions(self):
        q = self.search.text().strip()
        sessions = search_sessions(q) if q else load_index()
        self.session_list.blockSignals(True)
        self.session_list.clear()
        for item in sessions:
            title = item.get('title') or '未命名会话'
            model = item.get('model') or ''
            count = item.get('message_count', 0)
            updated = str(item.get('updated_at') or '')
            lw = QListWidgetItem(f"{title} ({count})\n{model}")
            lw.setToolTip(f"{title}\n{model}" if model else title)
            lw.setData(Qt.ItemDataRole.UserRole, item.get('id'))
            lw.setData(Qt.ItemDataRole.UserRole + 1, {
                'title': title,
                'model': model,
                'count': count,
                'updated': updated,
            })
            self.session_list.addItem(lw)
        self.session_list.blockSignals(False)
        self._highlight_active_session()

    def _highlight_active_session(self):
        if not self._session:
            return
        sid = self._session.get('id')
        for i in range(self.session_list.count()):
            it = self.session_list.item(i)
            if it.data(Qt.ItemDataRole.UserRole) == sid:
                self.session_list.blockSignals(True)
                self.session_list.setCurrentItem(it)
                self.session_list.blockSignals(False)
                break

    def _on_session_changed(self, current, _previous):
        if not current:
            self.trim_hint.hide()
            return
        sid = current.data(Qt.ItemDataRole.UserRole)
        if sid:
            if self._is_running:
                self._stop()
            target = load_session(sid)
            if not target:
                return
            previous = (self._session or {}).get('id')
            if sid != previous:
                if previous and self.input.toPlainText():
                    self._text_drafts[previous] = self.input.toPlainText()
                self._retry_image_input = None
                self._clear_attachments()
                self.input.setPlainText(self._text_drafts.pop(sid, ''))
            self._session = target
            self._render_messages()
            self._sync_send_enabled()

    def _new_session(self):
        if self._is_running:
            self._stop()
        self._retry_image_input = None
        previous = (self._session or {}).get('id')
        if previous and self.input.toPlainText():
            self._text_drafts[previous] = self.input.toPlainText()
        model = self._current_model()
        mid = str(model.get('id') or '') if model else ''
        mname = str(model.get('model') or '') if model else ''
        self._session = create_session(model_config_id=mid, model=mname)
        self._reload_sessions()
        self._render_messages()
        self._clear_attachments()
        self.input.clear()
        self.input.setFocus()
        self._sync_send_enabled()

    def _rename_session(self):
        if not self._session:
            return
        zh = self.language == 'zh'
        title, ok = QInputDialog.getText(
            self, '重命名会话' if zh else 'Rename session',
            '会话标题：' if zh else 'Title:',
            text=str(self._session.get('title') or ''),
        )
        if ok and title.strip():
            self._session = rename_session(self._session.get('id'), title.strip())
            self._reload_sessions()

    def _delete_session(self):
        if not self._session:
            return
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '删除会话' if zh else 'Delete session',
            f'确定删除会话「{self._session.get("title") or "当前会话"}」？' if zh else 'Delete current session?',
            danger=True,
        ):
            return
        if self._is_running:
            self._stop()
        sid = self._session.get('id')
        delete_session(sid)
        self._text_drafts.pop(sid, None)
        self._clear_attachments()
        self.input.clear()
        self._retry_image_input = None
        self._session = None
        self._reload_sessions()
        self._render_messages()
        self._sync_send_enabled()

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        set_subtitle_visible(self.page_subtitle, low_height)
        if getattr(self, '_top_chat_widget', None) is not None:
            self._top_chat_widget.setMinimumHeight(120 if low_height else 200)

    def _show_chat(self) -> None:
        self.empty.hide()
        self.chat.show()

    def _bind_bubble(self, bubble) -> None:
        if bubble is None or getattr(bubble, '_panel_bound', False):
            return
        bubble._panel_bound = True
        if bubble.role == 'user':
            return
        bubble.retry_requested.connect(lambda message_id=bubble.message_id: self._regenerate(message_id))
        bubble.copy_error_requested.connect(self._copy_error)

    def _copy_error(self, text: str) -> None:
        self._copy(redact_error(str(text or '')))

    def _sync_trim_hint(self, trimmed: bool | None = None):
        if trimmed is None:
            try:
                _, trimmed = trim_messages_for_request((self._session or {}).get('messages') or [])
            except ChatContextTooLargeError:
                trimmed = False
        self.trim_hint.setText(
            '仅裁剪发给模型的早期轮次，本地完整记录未删除。' if self.language == 'zh' else
            'Only earlier turns sent to the model were trimmed. Your full local history is kept.'
        )
        self.trim_hint.setVisible(trimmed)

    def _prepare_chat_request(self, messages, *, regenerate: bool = False):
        try:
            payload, trimmed = trim_messages_for_request(messages, regenerate=regenerate)
        except ChatContextTooLargeError:
            zh = self.language == 'zh'
            show_warning(
                self, '本次问题过长' if zh else 'This question is too long',
                f'问题与文本附件合计超过 {MAX_CONTEXT_CHARS:,} 字符。请缩短内容或分次发送。' if zh else
                f'The question and text attachments exceed {MAX_CONTEXT_CHARS:,} characters. Shorten or split the message.',
            )
            return None
        return payload, trimmed

    def _render_messages(self, *, trimmed: bool | None = None):
        """Rebuild the open session after a switch or an insertion in its history."""
        self._sync_trim_hint(trimmed)
        self._refresh_context_meter()
        self.controller.detach()
        messages = list((self._session or {}).get('messages') or [])
        if not self._session or not messages:
            self.chat.clear()
            self.chat.hide()
            self.empty.show()
            return
        self._show_chat()
        self.chat.set_messages(messages)
        pending_status = ''
        for message in messages:
            bubble = self.chat.bubble(message.get('id'))
            self._bind_bubble(bubble)
            if (
                bubble is not None
                and message.get('perf_stats')
                and str(message.get('status') or 'complete') in {'complete', 'stopped'}
            ):
                bubble.set_perf_stats(message.get('perf_stats'), zh=(self.language == 'zh'), live=False)
            if str(message.get('id') or '') == str(self._pending_id or ''):
                pending_status = str(message.get('status') or '')
        pending = self.chat.bubble(self._pending_id)
        if pending is not None and pending_status == 'pending':
            self.controller.attach(pending)

    def _copy(self, text: str):
        QApplication.clipboard().setText(text)
        zh = self.language == 'zh'
        QToolTip.showText(QCursor.pos(), '已复制' if zh else 'Copied')

    def _send(self):
        text = self.input.toPlainText().strip()
        model = self._current_model()
        zh = self.language == 'zh'
        if not text and not self._text_attachments and not self._image_attachments:
            return
        if self._worker is not None and self._worker.isRunning():
            return
        if self._stop_requested:
            return
        if model is None:
            self.refresh_llm_health_banner()
            return

        # 组合文本与附件
        parts = []
        for att in self._text_attachments:
            parts.append(f"[附件: {att['name']}]\n```\n{att['content']}\n```")
        if text:
            parts.append(text)
        full_text = '\n\n'.join(parts)

        # 视觉图片处理
        has_images = bool(self._image_attachments)
        supports_vision = bool(model.get('supports_vision', False))
        if has_images and not supports_vision:
            show_warning(self, '当前模型未开启视觉能力', '当前选中的内网模型未配置或不支持图片识别能力。')
            return

        stored_text = full_text
        if has_images:
            img_tags = ', '.join(f'[{img["name"]}]' for img in self._image_attachments)
            stored_text = f"{stored_text}\n(已附加图片: {img_tags})" if stored_text else f"(已附加图片: {img_tags})"

        prior = list((self._session or {}).get('messages') or [])
        request = self._prepare_chat_request([*prior, {'role': 'user', 'content': full_text}])
        if request is None:
            return
        payload, trimmed = request
        self._sync_trim_hint(trimmed)

        if self._session is None:
            self._session = create_session(model_config_id=str(model.get('id') or ''), model=str(model.get('model') or ''))

        img_refs = list(self._image_attachments)
        # 若带图片，只在当前向 LLM 发送的请求 payload 内存中组装 multi-modal blocks，
        # 并按网关 1 MB 安全预算自动优化图片载荷（不修改用户本地原图与灯箱高清预览）。
        if has_images:
            from ui.chat_kit.attachments import prepare_vision_data_uris
            import json as _json
            try:
                text_payload_bytes = len(_json.dumps(payload, ensure_ascii=False).encode('utf-8'))
            except Exception:
                text_payload_bytes = 0
            prepared = prepare_vision_data_uris(
                img_refs,
                max_total_raw_bytes=MAX_VISION_WIRE_RAW_BYTES,
                payload_text_bytes=text_payload_bytes,
            )
            if len(prepared) != len(img_refs):
                show_warning(self, '图片发送失败' if zh else 'Cannot send images',
                             '图片不可用或请求过大，请检查附件或缩短内容。' if zh else 'Check attachments or shorten the message.')
                return
            wire_img_refs = [
                {**img, 'data_uri': encoded['data_uri'], 'mime': encoded['mime']}
                for img, encoded in zip(img_refs, prepared)
            ]
            payload[-1]['content'] = _vision_content(full_text, wire_img_refs)
        self.input.clear()
        file_refs = list(self._text_attachments)
        attachments_meta = []
        live_attachments = []
        from tools.agent_core.token_estimator import WeightedCharTokenEstimator, format_token_count
        _est = WeightedCharTokenEstimator()
        for img in img_refs:
            meta = {
                'kind': 'image',
                'name': img['name'],
                'path': str(img.get('path') or ''),
                'size': int(img.get('size') or 0),
                'est_tokens': int(img.get('est_tokens') or 512),
            }
            attachments_meta.append(meta)
            live_attachments.append({**meta, 'data_uri': img.get('data_uri', '')})
        for f in file_refs:
            tok = int(f.get('est_tokens') or _est.estimate_text(str(f.get('content') or '')))
            meta = {
                'kind': 'file',
                'name': f['name'],
                'path': str(f.get('path') or ''),
                'size': int(f.get('size') or 0),
                'est_tokens': tok,
                'badge': f'~{format_token_count(tok)} tok',
            }
            attachments_meta.append(meta)
            live_attachments.append(meta)
        self._clear_attachments()

        append_kwargs = dict(
            model_config_id=model.get('id'), model=model.get('model'), config_name=model.get('name'),
            has_images=has_images,
        )
        if attachments_meta:
            append_kwargs['attachments'] = attachments_meta
            append_kwargs['display_content'] = text
        self._session = append_message(
            self._session.get('id'), 'user', stored_text,
            **append_kwargs,
        )
        user_id = self._session['messages'][-1]['id']
        pending = append_message(
            self._session.get('id'), 'assistant', '',
            model_config_id=model.get('id'), model=model.get('model'),
            config_name=model.get('name'), status='pending', reply_to_id=user_id,
        )
        self._session = pending
        self._pending_id = str((pending.get('messages') or [{}])[-1].get('id') or '')
        if has_images:
            self._retry_image_input = (user_id, full_text, wire_img_refs)

        self._show_chat()
        rows = list(self._session.get('messages') or [])
        if len(rows) >= 2:
            user_row = dict(rows[-2])
            if live_attachments:
                user_row['attachments'] = live_attachments
            self._bind_bubble(self.chat.append_message(user_row))
        pending_bubble = self.chat.append_message(rows[-1])
        self._bind_bubble(pending_bubble)
        self.controller.attach(pending_bubble)
        self._reload_sessions()
        self._refresh_context_meter()
        self._start_worker(payload, model)

    def _start_worker(self, messages, model):
        cfg = dict(model)
        cfg['enabled'] = True
        self._request_gen = int(getattr(self, '_request_gen', 0)) + 1
        gen = self._request_gen
        self._is_running = True
        self._stop_requested = False
        self._sync_running_state()
        self._live_answer = ''
        worker = _ChatWorker(messages, cfg, language=self.language)
        self._worker = worker
        worker.ai_event.connect(lambda ev, g=gen: self._on_ai_event_for_gen(g, ev))
        worker.completed.connect(lambda text, g=gen, w=worker: self._on_chat_ok_for_gen(g, text, w))
        worker.failed.connect(lambda msg, g=gen, w=worker: self._on_chat_fail_for_gen(g, msg, w))
        worker.finished.connect(lambda g=gen, w=worker: self._on_chat_done_for_gen(g, w))
        worker.start()
        settings = load_settings()
        settings['model_chat_last_model_id'] = str(model.get('id') or '')
        save_settings(settings)

    def _on_ai_event_for_gen(self, gen: int, event) -> None:
        if gen != getattr(self, '_request_gen', 0):
            return
        self._on_ai_event(event)

    def _on_chat_ok_for_gen(self, gen: int, text: str, worker=None) -> None:
        if gen != getattr(self, '_request_gen', 0):
            return
        perf_stats = getattr(worker, 'perf_stats', None) if worker is not None else None
        self._on_chat_ok(text, perf_stats=perf_stats)

    def _on_chat_fail_for_gen(self, gen: int, message: str, worker=None) -> None:
        if gen != getattr(self, '_request_gen', 0):
            return
        diag = getattr(worker, 'last_diagnostic', None) if worker is not None else None
        self._on_chat_fail(message, diagnostic=diag)

    def _on_chat_done_for_gen(self, gen: int, worker) -> None:
        if worker in self._stale_workers:
            self._stale_workers.remove(worker)
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass
        if getattr(self, '_closing', False):
            if self._worker is worker:
                self._worker = None
            return
        if gen != getattr(self, '_request_gen', 0):
            if self._stop_requested and not self._stale_workers and not self._is_running:
                self._stop_requested = False
                self.ping_status.setText('请求已停止' if self.language == 'zh' else 'The request was stopped.')
                self._sync_running_state()
            return
        self._on_chat_done()

    def _on_ai_event(self, event) -> None:
        """Route events to the open bubble. Only visible text is remembered."""

        if getattr(self, '_stop_requested', False):
            return
        kind = str(getattr(event, 'kind', '') or '')
        controller = getattr(self, 'controller', None)
        if controller is not None:
            controller.handle(event)
        if kind != 'text_delta':
            return
        piece = str(getattr(event, 'text', '') or '')
        if not piece:
            return
        self._live_answer += piece
        session = getattr(self, '_session', None)
        pending = getattr(self, '_pending_id', '')
        if session and pending:
            for item in session.get('messages') or []:
                if item.get('id') == pending:
                    item['content'] = self._live_answer
                    break
        if controller is not None:
            return
        body = getattr(self, '_pending_body', None)
        if body is not None:
            body.setText(self._live_answer)

    def _on_chat_ok(self, text: str, perf_stats: dict | None = None):
        if getattr(self, '_stop_requested', False):
            return
        if perf_stats is None and self._worker is not None:
            perf_stats = getattr(self._worker, 'perf_stats', None)
        session = getattr(self, '_session', None)
        pending = getattr(self, '_pending_id', '')
        if session and pending:
            updated = update_message(
                session.get('id'), pending,
                content=text, status='complete', perf_stats=perf_stats,
            )
            if updated is not None:
                self._session = updated
        chat = getattr(self, 'chat', None)
        controller = getattr(self, 'controller', None)
        if chat is not None and controller is not None and pending:
            bubble = chat.bubble(pending)
            if bubble is not None:
                controller.complete(text)
                if perf_stats:
                    bubble.set_perf_stats(perf_stats, zh=(self.language == 'zh'), live=False)
        if hasattr(self, 'llm_banner'):
            self.llm_banner.clear_banner()
        self._refresh_context_meter()

    def _on_chat_fail(self, message: str, *, diagnostic=None):
        if self._stop_requested:
            return
        from tools.llm_health import classify_llm_error
        reason = redact_error(message)
        diag = diagnostic or classify_llm_error(message=reason)
        display_text = diag.format_message(self.language) if (diag.is_outage or diag.status_code == 413) else reason
        if self._session and self._pending_id:
            updated = update_message(
                self._session.get('id'), self._pending_id,
                content=display_text, status='failed',
            )
            if updated is not None:
                self._session = updated
            bubble = self.chat.bubble(self._pending_id)
            if bubble is not None:
                self.controller.fail(display_text)
        self.ping_status.setText(diag.title(self.language))
        self.refresh_llm_health_banner(explicit_diagnostic=diag)

    def _on_chat_done(self):
        self._is_running = False
        self._stop_requested = False
        self._sync_running_state()
        self._worker = None

    def _stop(self):
        zh = self.language == 'zh'
        self._request_gen = int(getattr(self, '_request_gen', 0)) + 1
        self._stop_requested = True
        worker = self._worker
        partial_stats = (
            worker.current_perf_stats()
            if worker is not None and hasattr(worker, 'current_perf_stats')
            else None
        )
        if worker is not None:
            worker.cancel()
            self._stale_workers.append(worker)
            self._worker = None
        text = ''
        bubble = self.chat.bubble(self._pending_id) if self._pending_id else None
        if bubble is not None:
            self.controller.stop()
            if partial_stats:
                bubble.set_perf_stats(partial_stats, zh=zh, live=False)
            text = bubble.visible_text()
        elif self._session and self._pending_id:
            for msg in self._session.get('messages') or []:
                if msg.get('id') == self._pending_id:
                    text = str(msg.get('content') or '')
                    break
        if self._session and self._pending_id:
            updated = update_message(
                self._session.get('id'), self._pending_id,
                content=text, status='stopped', perf_stats=partial_stats,
            )
            if updated is not None:
                self._session = updated
        # Keep this panel from dispatching a replacement while its old HTTP request is closing.
        self._is_running = False
        self._stop_requested = bool(self._stale_workers)
        self._pending_id = ''
        if self._stop_requested:
            self.ping_status.setText('正在关闭模型请求…' if zh else 'Closing the model request…')
        else:
            self.ping_status.setText('请求已停止' if zh else 'The request was stopped.')
        self._sync_running_state()

    def _regenerate(self, message_id: str | None = None):
        if not self._session or self._is_running or self._stop_requested:
            return
        messages = list(self._session.get('messages') or [])
        end = len(messages)
        reply_to_id = None
        if message_id:
            retry_index = next((i for i, item in enumerate(messages)
                                if item.get('id') == message_id and item.get('role') == 'assistant'), None)
            if retry_index is None:
                return
            end = retry_index
            reply_to_id = messages[retry_index].get('reply_to_id')
        user_index = next((i for i in range(end - 1, -1, -1) if messages[i].get('role') == 'user'
                           and (not reply_to_id or messages[i].get('id') == reply_to_id)), None)
        if user_index is None:
            return
        user = messages[user_index]
        user_id = user['id']
        prompt = str(user.get('content') or '')
        footer = prompt.rsplit('\n', 1)[-1]
        had_images = user.get('has_images') is True or (
            footer.startswith('(已附加图片: [') and footer.endswith('])')
        )
        model = self._current_model()
        if model is None:
            return
        images = []
        if had_images:
            zh = self.language == 'zh'
            if not model.get('supports_vision'):
                show_warning(self, '请选择支持视觉的模型' if zh else 'Select a vision model',
                             '重试原问题需要识别图片。' if zh else 'Retrying this question requires image input.')
                return
            cached = self._retry_image_input
            if cached is not None and cached[0] == user_id:
                _, prompt, images = cached
            else:
                att_imgs = [
                    a for a in (user.get('attachments') or [])
                    if isinstance(a, dict) and a.get('kind') == 'image'
                ]
                if not att_imgs:
                    show_warning(self, '请重新附加原图片' if zh else 'Attach the original images again',
                                 '原图片当前不可用。请重新添加图片并发送原问题。' if zh else
                                 'The original images are unavailable. Attach them and send the question again.')
                    return
                from ui.chat_kit.attachments import prepare_vision_data_uris
                prepared = prepare_vision_data_uris(
                    [str(a.get('path') or '') for a in att_imgs],
                    max_total_raw_bytes=MAX_VISION_WIRE_RAW_BYTES,
                )
                if len(prepared) != len(att_imgs):
                    show_warning(self, '请重新附加原图片' if zh else 'Attach the original images again',
                                 '原图片读取失败。请重新添加图片并发送原问题。' if zh else
                                 'Failed to read the original images. Attach them and send again.')
                    return
                images = [
                    {**image, 'data_uri': encoded['data_uri'], 'mime': encoded['mime']}
                    for image, encoded in zip(att_imgs, prepared)
                ]
                # Only remove the generated image footer, never the stored text attachments.
                if footer.startswith('(已附加图片: [') and footer.endswith('])'):
                    prompt = prompt[:len(prompt) - len(footer)].rstrip()
        if not prompt and not images:
            return
        request = self._prepare_chat_request([*messages[:user_index], {**user, 'content': prompt}], regenerate=True)
        if request is None:
            return
        payload, trimmed = request
        if images:
            import json
            payload[-1]['content'] = _vision_content(prompt, images)
            if len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > 920 * 1024:
                show_warning(self, '图片请求过大' if zh else 'Request too large',
                             '请缩短内容或减少图片后再发送。' if zh else 'Shorten the message or send fewer images.')
                return
        pending_id = uuid.uuid4().hex
        pending = append_message(
            self._session.get('id'), 'assistant', '',
            model_config_id=model.get('id'), model=model.get('model'),
            config_name=model.get('name'), status='pending', reply_to_id=user_id, message_id=pending_id,
        )
        if pending is None:
            return
        self._session = pending
        self._pending_id = pending_id
        self._render_messages(trimmed=trimmed)
        self._start_worker(payload, model)

    def _set_ping_state(self, state: str, label: str, tooltip: str = ''):
        self.ping_btn.setProperty('pingState', state)
        self.ping_btn.setText(label)
        if tooltip:
            self.ping_btn.setToolTip(tooltip)
        self.ping_btn.style().unpolish(self.ping_btn)
        self.ping_btn.style().polish(self.ping_btn)
        self.ping_btn.update()

    def _ping_current(self):
        if getattr(self, '_closing', False) or self._is_ping_running():
            return
        model = self._current_model()
        zh = self.language == 'zh'
        if model is None:
            self.refresh_llm_health_banner()
            return
        cfg = dict(model)
        cfg['enabled'] = True
        self.ping_btn.setEnabled(False)
        if hasattr(self, 'llm_banner') and self.llm_banner.mode == 'outage':
            self.llm_banner.set_retrying(True)
        self.ping_status.setText('正在测试…' if zh else 'Testing…')
        self._set_ping_state('testing', '◌ 测试中…' if zh else '◌ Testing…', '正在测试连通性…' if zh else 'Testing connectivity…')
        worker = _PingWorker(cfg)
        self._ping_worker = worker
        worker.completed.connect(lambda payload, w=worker: self._on_ping(payload, w))
        worker.finished.connect(lambda w=worker: self._on_ping_finished(w))
        worker.start()

    def _on_ping_finished(self, worker) -> None:
        if worker in self._stale_ping_workers:
            self._stale_ping_workers.remove(worker)
        if self._ping_worker is worker:
            self._ping_worker = None
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass
        if not getattr(self, '_closing', False):
            self.ping_btn.setEnabled(True)

    def agent_is_running(self) -> bool:
        workers = list(self._stale_workers) + list(self._stale_ping_workers)
        if self._worker is not None:
            workers.append(self._worker)
        if self._ping_worker is not None:
            workers.append(self._ping_worker)
        for worker in workers:
            try:
                if worker.isRunning():
                    return True
            except RuntimeError:
                continue
        return False

    def agent_shutdown_cleanup(self) -> bool:
        """Cancel active chat/ping workers without blocking the GUI thread."""
        self._closing = True
        self._request_gen = int(getattr(self, '_request_gen', 0)) + 1
        self._stop_requested = True
        if self._worker is not None:
            try:
                self._worker.cancel()
            except Exception:
                pass
            if self._worker not in self._stale_workers:
                self._stale_workers.append(self._worker)
            self._worker = None
        for worker in list(self._stale_workers):
            try:
                worker.cancel()
            except Exception:
                pass
            try:
                if not worker.isRunning():
                    self._stale_workers.remove(worker)
                    worker.deleteLater()
            except RuntimeError:
                if worker in self._stale_workers:
                    self._stale_workers.remove(worker)
        if self._ping_worker is not None:
            if self._ping_worker not in self._stale_ping_workers:
                self._stale_ping_workers.append(self._ping_worker)
            self._ping_worker = None
        for worker in list(self._stale_ping_workers):
            try:
                if not worker.isRunning():
                    self._stale_ping_workers.remove(worker)
                    worker.deleteLater()
            except RuntimeError:
                if worker in self._stale_ping_workers:
                    self._stale_ping_workers.remove(worker)
        return not self.agent_is_running()

    def _open_skill_manager(self):
        dialog = SkillManagerDialog(self, language=self.language)
        dialog.exec()

    def _on_ping(self, payload: dict, worker=None):
        if getattr(self, '_closing', False):
            return
        if worker is not None and self._ping_worker is not None and worker is not self._ping_worker:
            return
        if worker is not None and (worker is not self._ping_worker or worker.cfg != self._current_model()):
            if hasattr(self, 'llm_banner'):
                self.llm_banner.set_retrying(False)
            self.ping_status.clear()
            self._set_ping_state('idle', '测试连通性' if self.language == 'zh' else 'Test connection')
            return
        zh = self.language == 'zh'
        data = payload if isinstance(payload, dict) else {}
        name = data.get('name') or ''
        model = data.get('model') or ''
        elapsed = data.get('elapsed_ms')
        if hasattr(self, 'llm_banner'):
            self.llm_banner.set_retrying(False)
        if data.get('ok'):
            detail = (
                f'成功 · {name} · {model} · {elapsed} ms' if zh else
                f'OK · {name} · {model} · {elapsed} ms'
            )
            self.ping_status.setText(detail)
            self._set_ping_state('ok', f'● {elapsed}ms' if elapsed is not None else ('● 已连通' if zh else '● OK'), detail)
            if hasattr(self, 'llm_banner'):
                self.llm_banner.clear_banner()
        else:
            from tools.llm_health import classify_llm_error
            diag = data.get('diagnostic') or classify_llm_error(message=str(data.get('error') or ''))
            detail = (
                f'失败 · {elapsed} ms · {data.get("error") or ""}' if zh else
                f'Failed · {elapsed} ms · {data.get("error") or ""}'
            )
            self.ping_status.setText(detail)
            self._set_ping_state('fail', '● 失败' if zh else '● Failed', detail)
            self.refresh_llm_health_banner(explicit_diagnostic=diag)
