"""Bounded Agent presentation for the unified data-center workbench.

The widget consumes the UI-independent :class:`AgentEvent` contract and emits
user intent signals. It never creates a model client, database connection,
driver, or tool registry. The reasoning channel accepts only explicit
provider-supplied deltas/summaries; it never infers hidden model reasoning.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from typing import Any, Mapping
import uuid
import weakref

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from tools.data_center.contracts import AgentEvent
from tools.data_center.sql_script import format_sql_with_semicolons
from tools.sql_tool import normalize_sql_text
from ui import layout_metrics as _lm
from ui.chat_kit import ChatView, MessageBubble
from ui.design_system import apply_button, apply_surface
from ui.field_metrics import apply_caption
from ui.motion import motion_enabled
from ui.theme_manager import ThemeManager


DEFAULT_CHANNEL_LIMITS: dict[str, int] = {
    "reasoning": 6_000,
    "answer": 12_000,
    "evidence": 6_000,
    "sql": 8_000,
    "result": 8_000,
}

_TERMINAL_EVENTS = {"final", "needs_clarification", "cancelled", "failed", "budget_exhausted"}
_REASONING_EVENTS = {"model_reasoning_delta", "reasoning_delta", "reasoning_summary"}
_TEXT_EVENTS = {"model_text_delta", "text_delta"}
_TOOL_EVENTS = {"tool_call", "tool_started", "tool_result"}


def _event_name(value: Any) -> str:
    """Normalize an enum or string event type without importing a runner."""

    raw = getattr(value, "value", value)
    return str(raw or "").strip().lower()


_SQL_FENCE_BLOCK_RE = re.compile(
    r"(```(?:sql|oracle|mysql|plsql)[ \t]*\r?\n)([\s\S]*?)(\r?\n```)",
    re.IGNORECASE,
)


def _first_select(text: str) -> str:
    match = re.search(r"(?is)\bselect\b\s+.+?(?:;|$)", text or "")
    if match is None:
        return ""
    return match.group(0).strip()


def _has_sql_fence(markdown_text: str) -> bool:
    return _SQL_FENCE_BLOCK_RE.search(str(markdown_text or "")) is not None


def _normalize_sql_fences(markdown_text: str) -> str:
    """Ensure every SQL statement inside Markdown ```sql blocks ends with `;`."""
    text = str(markdown_text or "")
    if "```" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        body = match.group(2)
        formatted = format_sql_with_semicolons(body)
        return f"{match.group(1)}{formatted or body}{match.group(3)}"

    return _SQL_FENCE_BLOCK_RE.sub(_replace, text)


def _bounded_label(value: Any, limit: int = 160) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


_FAILURE_REASON_TEXT = {
    "parse_failed": ("模型工具调用格式无法识别", "The model tool-call format could not be recognized."),
    "tool_rejected": ("模型调用了不允许的工具", "The model called a tool that is not allowed."),
    "empty_output": ("模型没有输出内容", "The model returned no output."),
}


def empty_answer_text(reason: str, language: str = "zh") -> str:
    """User-facing empty answer. Never show the English failure code."""

    pair = _FAILURE_REASON_TEXT.get(str(reason or "").strip())
    if pair is None:
        if language == "zh":
            return "这次没有返回查询内容。"
        return "The run returned no query content."
    return pair[0] if language == "zh" else pair[1]


def _query_worker_notice(payload: Mapping[str, Any]) -> str | None:
    """Accept only the scalar worker-state fields produced by the runner."""

    context_status = payload.get("context_status")
    if type(context_status) is not str or context_status != "deferred":
        return None
    pending = payload.get("query_worker_pending")
    status = payload.get("query_worker_status")
    if type(pending) is not bool or type(status) is not str:
        return None
    if pending is True and status == "pending":
        return "pending"
    if pending is False and status == "unverified":
        return "unverified"
    return None


@dataclass
class _BoundedChannel:
    """Small incremental text buffer with a hard display cap."""

    limit: int
    marker: str = ""
    value: str = ""
    truncated: bool = False

    def append(self, text: Any) -> str:
        if self.truncated or text is None:
            return ""
        chunk = str(text)
        if not chunk:
            return ""
        remaining = max(0, int(self.limit) - len(self.value))
        if len(chunk) <= remaining:
            self.value += chunk
            return chunk
        accepted = chunk[:remaining]
        self.value += accepted
        self.truncated = True
        suffix = self.marker or f"\n… 显示已截断（上限 {self.limit} 字符）"
        return accepted + suffix

    @property
    def display(self) -> str:
        if self.truncated:
            return self.value + (self.marker or f"\n… 显示已截断（上限 {self.limit} 字符）")
        return self.value


@dataclass(frozen=True)
class _QueuedEvent:
    event: AgentEvent
    generation: int


class AgentEventFacade:
    """Generation-bound event sink captured by one host run.

    A worker can retain this callable while a panel is rebound to another
    run.  Its generation is carried with every queued event, so late events
    from the old host cannot append to the new run even when identifiers are
    accidentally reused.
    """

    __slots__ = ("_panel_ref", "generation")

    def __init__(self, panel: "DataCenterAgentPanel", generation: int):
        self._panel_ref = weakref.ref(panel)
        self.generation = int(generation)

    def __call__(self, event: AgentEvent) -> None:
        panel = self._panel_ref()
        if panel is not None:
            panel.queue_event(event, generation=self.generation)

    def emit(self, event: AgentEvent) -> None:
        self(event)

    def post(self, event: AgentEvent) -> None:
        self(event)


class _EventSignalBridge(QObject):
    """Owns the queued signal so a worker never needs to know about Qt UI."""

    received = pyqtSignal(object)


class DataCenterAgentPanel(QWidget):
    """A compact, bilingual Agent event surface for a bound workbench.

    The panel is deliberately host-agnostic.  Call :meth:`start_run`, keep
    the returned :class:`AgentEventFacade`, and feed it pure ``AgentEvent``
    objects from a worker.  All widget mutations happen on the panel's Qt
    thread through a queued signal.
    """

    stop_requested = pyqtSignal(str)
    cancel_requested = pyqtSignal(str)
    cancel_pending = pyqtSignal(str)
    cancel_pending_changed = pyqtSignal(bool)
    copy_sql_requested = pyqtSignal(str)
    put_sql_requested = pyqtSignal(str)
    put_sql_with_lineage_requested = pyqtSignal(str, object)
    manual_sql_requested = pyqtSignal(str)
    run_sql_requested = pyqtSignal(str)
    run_sql_with_lineage_requested = pyqtSignal(str, object)
    prompt_send_requested = pyqtSignal(str)
    new_conversation_requested = pyqtSignal()
    event_received = pyqtSignal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        target: str = "—",
        model: str = "—",
        run_id: str = "",
        tab_id: str = "",
        channel_limits: Mapping[str, int] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("data-center-agent-panel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        limits = dict(DEFAULT_CHANNEL_LIMITS)
        if channel_limits:
            for key, value in channel_limits.items():
                try:
                    limits[key] = max(1, int(value))
                except (TypeError, ValueError):
                    continue
        self._limits = limits
        self._channels: dict[str, _BoundedChannel] = {
            key: _BoundedChannel(value) for key, value in limits.items()
        }
        self._query_ids: list[str] = []
        self._evidence_ids: list[str] = []
        self._run_id = ""
        self._tab_id = ""
        self._binding_generation = 0
        self._last_sequence = 0
        self._active = False
        self._stop_was_requested = False
        self._is_cancel_pending = False
        self._terminal_seen: str | None = None
        self._disposed = False
        self._motion_is_enabled = motion_enabled()
        self._narrow_mode: bool | None = None
        self._display_language = "zh"
        self._display_mode = "query"
        self._phase_texts = ("未绑定运行", "No run bound")
        self._result_status_texts = ("尚无最终结果", "No final result yet")
        self._result_status_role = "neutral"
        self._turn_text = ""
        self._turn_prefix = ""
        self._chat_answer = None
        self._tool_rows = {}
        self._tool_timings: dict[str, tuple[int, float, str, str]] = {}
        self._tool_step_seq = 0
        self._failure_reason = ""
        self._first_query_failure: tuple[str, str, str] | None = None
        self._count_results: dict[str, tuple[int, bool]] = {}
        self._seen_sql_keys: set[str] = set()
        self._input_composing = False
        self._active_target_lineage: object = None
        self._channel_sql_lineage: object = None
        self._bubble_lineages: dict[str, object] = {}

        self._build_ui(target=target, model=model)

        # Explicit QueuedConnection makes the worker/UI boundary clear even
        # when a synthetic source emits from the panel's own thread.
        self._event_bridge = _EventSignalBridge(self)
        self._event_bridge.received.connect(
            self._consume_queued_event,
            Qt.ConnectionType.QueuedConnection,
        )
        self.event_received.connect(
            self._consume_signal_event,
            Qt.ConnectionType.QueuedConnection,
        )
        self._apply_theme_roles()
        self.set_display_context(self._display_language, self._display_mode)
        self._refresh_send_availability()
        if run_id or tab_id:
            self.start_run(run_id, tab_id, target=target, model=model)
        # Start from the compact arrangement so a host may create the panel
        # directly at sidebar width before Qt has a chance to enforce the
        # wider layout's size hint.  A subsequent resize switches to wide.
        self._apply_narrow_layout(True)

    # ------------------------------------------------------------------
    # Public host seam
    # ------------------------------------------------------------------
    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def tab_id(self) -> str:
        return self._tab_id

    @property
    def binding_generation(self) -> int:
        return self._binding_generation

    @property
    def last_sequence(self) -> int:
        return self._last_sequence

    def set_display_context(self, language: str, mode: str) -> None:
        """Update presentation copy for the host-selected language and mode.

        This method deliberately changes labels, placeholders and tooltips only.
        It does not touch the fixed run target, model choice, controller,
        snapshot, event generation, queued events, or cancellation state.
        """

        language_value = str(language or "").strip().lower()
        self._display_language = "zh" if language_value.startswith("zh") else "en"
        mode_value = str(mode or "").strip().lower()
        self._display_mode = mode_value if mode_value in {"query", "draft"} else "query"
        zh = self._display_language == "zh"
        draft = self._display_mode == "draft"

        self.eyebrow_label.setText("数据中心 · AGENT" if zh else "DATA CENTER · AGENT")
        self.title_label.setText(
            ("草稿助手" if draft else "只读查询助手") if zh else
            ("Draft assistant" if draft else "Read-only query assistant")
        )
        self.title_label.setAccessibleName("Agent 面板标题" if zh else "Agent panel title")
        subtitle = (
            ("草稿模式不访问数据库；生成内容需人工检查。" if draft else "仅显示模型明确提供的摘要与工具证据。")
            if zh else
            ("Draft mode does not access the database; review generated content before use." if draft else
             "Shows only explicit provider summaries and tool evidence.")
        )
        self._preview_subtitle.setProperty("fullCopy", subtitle)
        self._preview_subtitle.setText(subtitle)
        self._preview_subtitle.setToolTip(subtitle)
        self.title_label.setToolTip(subtitle)
        self._apply_preview_subtitle_elision()
        self.preview_badge.setText(
            ("草稿" if draft else "只读") if zh else
            ("Draft" if draft else "Read-only")
        )
        mode_description = (
            ("草稿模式：不访问数据库，也不执行生成内容。" if draft else "只读查询会通过工具执行；没有查询证据时，回答尚未核对数据库。")
            if zh else
            ("Draft mode: no database access and generated content is not executed." if draft else
             "Read-only query runs through tools; an answer without query evidence has not been checked against the database.")
        )
        self.preview_badge.setToolTip(mode_description)
        self.preview_badge.setAccessibleName(
            ("草稿模式" if draft else "只读模式") if zh else
            ("Draft mode" if draft else "Read-only mode")
        )
        self.read_only_label.setText(
            ("草稿 · 不访问数据库" if draft else "只读模式") if zh else
            ("Draft · no database access" if draft else "Read-only")
        )
        self.read_only_label.setAccessibleName(
            ("草稿模式" if draft else "只读模式") if zh else
            ("Draft mode" if draft else "Read-only mode")
        )
        self.read_only_label.setToolTip(mode_description)
        self.setToolTip("")
        self.target_caption.setText("目标" if zh else "Target")
        self.model_caption.setText("模型" if zh else "Model")
        self.new_conversation_button.setText("新建对话" if zh else "New chat")
        self.new_conversation_button.setAccessibleName("新建 Agent 对话" if zh else "Start a new Agent chat")
        self.new_conversation_button.setToolTip("开始新的对话" if zh else "Start a new conversation")
        self.stop_button.setText("停止" if zh else "Stop")
        self.stop_button.setAccessibleName("停止 Agent 运行" if zh else "Stop Agent run")
        self.stop_button.setToolTip("请求停止当前运行" if zh else "Request cancellation of the active run")
        self.prompt_caption.setText("向 Agent 提问" if zh else "Ask the Agent")
        self.prompt_input.setPlaceholderText(
            ("描述要生成的 SQL 草稿；输入 @ 可引用表名（草稿模式不访问数据库）" if draft else "问我任何问题，输入 @ 可选择表并带入上下文（Enter 发送，Shift+Enter 换行）")
            if zh else
            ("Describe a SQL draft; type @ to reference a table" if draft else
             "Ask anything, type @ to reference tables (Enter to send, Shift+Enter for newline)")
        )
        self.prompt_input.setAccessibleName("Agent 提问" if zh else "Agent prompt")
        self.send_button.setText("发送" if zh else "Send")
        self.send_button.setAccessibleName("发送 Agent 提问" if zh else "Send Agent prompt")
        self.send_button.setToolTip("发送当前提问" if zh else "Send the current prompt")
        self.conversation_title.setText("回答流" if zh else "Conversation")
        self.reasoning_caption.setText(
            "思考摘要 · 仅显示模型明确提供的摘要/增量" if zh else
            "Reasoning summary · only explicit provider content is shown"
        )
        self.answer_caption.setText(
            "正文回答 · 验证、推断与截断状态由事件标记" if zh else
            "Answer · verification, inference, and truncation are event-marked"
        )
        self.evidence_title.setText("工具证据" if zh else "Tool evidence")
        self.sql_caption.setText("已查 SQL" if zh else "Queried SQL")
        self.copy_sql_button.setText("复制 SQL" if zh else "Copy SQL")
        self.put_sql_button.setText("应用到编辑器" if zh else "Apply to editor")
        self.copy_sql_button.setToolTip("复制已显示的完整 SQL" if zh else "Copy the complete displayed SQL")
        self.put_sql_button.setToolTip(
            "将已显示的完整 SQL 放入手动编辑器" if zh else
            "Insert the complete displayed SQL into the manual editor"
        )
        self.result_caption.setText("结果预览" if zh else "Result preview")
        self.result_status_label.setToolTip(
            "验证与截断状态来自 Agent 事件" if zh else
            "Verification and truncation status comes from Agent events"
        )
        self.query_id_label.setToolTip("只读工具返回的 query ID" if zh else "Query IDs returned by read-only tools")
        self._apply_target_label_elision()
        self._set_placeholder_copy()
        self._apply_phase_copy()
        self._apply_result_status_copy()
        for key, channel in self._channels.items():
            channel.marker = self._truncation_marker(key)
            view = self._channel_view(key)
            view.setPlainText(channel.display)
            if channel.truncated:
                view.setToolTip(self._truncation_tooltip(key, channel.limit))
        self._refresh_query_label()
        if self.progress_bar.property("hasProgress") is not True:
            self.progress_bar.setFormat("等待模型提供进度" if zh else "Waiting for provider progress")
        if self._terminal_seen and self._failure_reason:
            self._paint_chat_answer(markdown=True)

    def set_known_tables(self, tables: list[str] | tuple[str, ...]) -> None:
        seen: set[str] = set()
        cleaned: list[str] = []
        for item in tables or ():
            name = str(item or "").strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                cleaned.append(name)
        self._known_tables = cleaned[:80]

    def _open_table_mention_menu(self, _checked: bool = False, *, strip_at: bool = False) -> None:
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        tables = getattr(self, "_known_tables", [])
        if not tables:
            act = menu.addAction("暂无已扫描表（请先展开连接或扫描结构）")
            act.setEnabled(False)
        else:
            for name in tables[:30]:
                act = menu.addAction(f"@{name}")
                act.triggered.connect(lambda _c=False, t=name, sa=strip_at: self._insert_table_mention(t, strip_at=sa))
        btn = getattr(self, "mention_table_btn", self.prompt_input)
        menu.exec(btn.mapToGlobal(btn.rect().topLeft()))

    def _insert_table_mention(self, table_name: str, *, strip_at: bool = False) -> None:
        cursor = self.prompt_input.textCursor()
        if strip_at and cursor.position() > 0:
            text_before = self.prompt_input.toPlainText()[:cursor.position()]
            if text_before.endswith("@"):
                cursor.deletePreviousChar()
        cursor.insertText(f"@{table_name} ")
        self.prompt_input.setTextCursor(cursor)
        self.prompt_input.setFocus()

    def _open_template_menu(self, _checked: bool = False) -> None:
        from PyQt6.QtWidgets import QMenu
        templates = (
            ("排查 SQL 报错并给安全改写", "请排查下面 SQL 执行报错原因，并给出：① 查询验证 SQL；② OceanBase Oracle 兼容的安全改写（如 MERGE INTO）：\n"),
            ("改写为 MERGE（存在则更新、不存在则插入）", "请将下面的 INSERT 语句改写为 OceanBase Oracle 兼容的 MERGE INTO 安全写法，并补充一条验证查询 SQL：\n"),
            ("OceanBase 执行计划与索引优化", "请分析下面 SQL 的执行瓶颈、索引命中情况，并给出 OceanBase Oracle 优化后的 SQL：\n"),
            ("查看表结构与主键/唯一约束", "请查询目标表的字段、主键/唯一约束以及前 20 条样例数据："),
        )
        menu = QMenu(self)
        for label, body in templates:
            act = menu.addAction(label)
            act.triggered.connect(lambda _c=False, text=body: self._apply_prompt_template(text))
        btn = getattr(self, "template_btn", self.prompt_input)
        menu.exec(btn.mapToGlobal(btn.rect().topLeft()))

    def _apply_prompt_template(self, template_text: str) -> None:
        existing = self.prompt_input.toPlainText().strip()
        combined = f"{template_text}{existing}" if existing else template_text
        self.prompt_input.setPlainText(combined)
        cursor = self.prompt_input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.prompt_input.setTextCursor(cursor)
        self.prompt_input.setFocus()

    def _truncation_marker(self, channel: str) -> str:
        if self._display_language == "zh":
            return f"\n… 显示已截断（上限 {self._limits.get(channel, 0)} 字符）"
        return f"\n… display truncated ({self._limits.get(channel, 0)} character limit)"

    def _truncation_tooltip(self, channel: str, limit: int) -> str:
        return (
            f"此区域已达到显示上限：{limit} 字符" if self._display_language == "zh" else
            f"This channel reached its {limit}-character display limit"
        )

    def _channel_view(self, name: str) -> QPlainTextEdit:
        return {
            "reasoning": self.reasoning_view,
            "answer": self.answer_view,
            "evidence": self.evidence_view,
            "sql": self.sql_view,
            "result": self.result_preview_view,
        }[name]

    def _set_placeholder_copy(self) -> None:
        zh = self._display_language == "zh"
        copies = {
            "reasoning": ("等待模型明确提供的摘要…", "Waiting for an explicit provider summary…"),
            "answer": ("尚无回答", "No answer yet"),
            "evidence": ("尚无工具调用", "No tool calls yet"),
            "sql": ("尚无 SQL", "No SQL yet"),
            "result": ("尚无结果预览", "No result preview yet"),
        }
        for name, view in (
            ("reasoning", self.reasoning_view), ("answer", self.answer_view),
            ("evidence", self.evidence_view), ("sql", self.sql_view),
            ("result", self.result_preview_view),
        ):
            view.setPlaceholderText(copies[name][0 if zh else 1])

    def _apply_phase_copy(self) -> None:
        text = self._phase_texts[0 if self._display_language == "zh" else 1]
        self.phase_label.setText(_bounded_label(text, 160) or "—")
        self.phase_label.setToolTip(text or "—")

    def _apply_result_status_copy(self) -> None:
        text = self._result_status_texts[0 if self._display_language == "zh" else 1]
        self.result_status_label.setText(_bounded_label(text, 220))
        first = self._first_query_failure
        self.result_status_label.setToolTip(
            (first[0 if self._display_language == "zh" else 1] + "\n" + first[2]) if first is not None else
            self._copy("验证状态来自 Agent 事件", "Verification status comes from Agent events")
        )
        self.result_status_label.setProperty("statusRole", self._result_status_role)
        style = self.result_status_label.style()
        if style is not None:
            style.unpolish(self.result_status_label)
            style.polish(self.result_status_label)

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_cancel_pending(self) -> bool:
        return self._is_cancel_pending

    @property
    def channel_limits(self) -> dict[str, int]:
        return dict(self._limits)

    def start_run(
        self,
        run_id: str,
        tab_id: str,
        *,
        target: str | None = None,
        model: str | None = None,
        clear: bool = True,
    ) -> AgentEventFacade:
        """Bind a new host run and return its generation-bound event sink."""

        self._binding_generation += 1
        self._run_id = str(run_id or "")
        self._tab_id = str(tab_id or "")
        self._last_sequence = 0
        self._active = True
        self._stop_was_requested = False
        self._terminal_seen = None
        self._failure_reason = ""
        self._set_cancel_pending(False)
        if target is not None:
            self._set_value_label(self.target_value_label, target, limit=180)
            self._apply_target_label_elision()
        if model is not None:
            self._set_value_label(self.model_value_label, model, limit=180)
        if clear:
            self._reset_channels()
        else:
            self._first_query_failure = None
            self._count_results.clear()
            self._set_result_status("尚无最终结果", "neutral", "No final result yet")
        self._set_phase("等待 Agent 事件…", "Waiting for Agent events…")
        self._set_progress_value(None)
        self.stop_button.setEnabled(True)
        self._refresh_send_availability()
        self.copy_sql_button.setEnabled(True)
        self.put_sql_button.setEnabled(True)
        self.copy_sql_button.setToolTip(
            "复制已显示的完整 SQL" if self._display_language == "zh" else "Copy the complete displayed SQL"
        )
        self.put_sql_button.setToolTip(
            "将已显示的完整 SQL 放入手动编辑器" if self._display_language == "zh" else
            "Insert the complete displayed SQL into the manual editor"
        )
        return AgentEventFacade(self, self._binding_generation)

    # Alias used by small preview hosts.
    bind_run = start_run

    def event_sink(self) -> AgentEventFacade:
        """Return a sink tied to the current generation."""

        return AgentEventFacade(self, self._binding_generation)

    def queue_event(self, event: AgentEvent, generation: int | None = None) -> None:
        """Queue a DTO from any thread for UI-thread consumption."""

        if self._disposed or not isinstance(event, AgentEvent):
            return
        bound_generation = self._binding_generation if generation is None else int(generation)
        self._event_bridge.received.emit(_QueuedEvent(event, bound_generation))

    post_event = queue_event

    def reset_run(self) -> None:
        """Invalidate all previously captured sinks and clear the panel."""

        self._binding_generation += 1
        self._run_id = ""
        self._tab_id = ""
        self._last_sequence = 0
        self._active = False
        self._stop_was_requested = False
        self._terminal_seen = None
        self._failure_reason = ""
        self._set_cancel_pending(False)
        self._bubble_lineages.clear()
        self._channel_sql_lineage = None
        self.chat.clear()
        self._reset_channels()
        self._set_phase("未绑定运行", "No run bound")
        self._set_progress_value(None)
        self.stop_button.setEnabled(False)
        self._refresh_send_availability()

    def acknowledge_prompt(self, prompt: str | None = None) -> bool:
        """Clear a prompt after the host has accepted that exact request.

        When ``prompt`` is supplied, a newer user edit is preserved rather
        than being cleared by a late host acknowledgement.
        """

        current = self.prompt_input.toPlainText().strip()
        if not current:
            return False
        if prompt is not None and str(prompt).strip() != current:
            return False
        self.chat.append_message({"id": uuid.uuid4().hex, "role": "user", "content": current})
        self._ensure_chat_answer()
        self.prompt_input.clear()
        self._sync_compact_rail()
        self.chat.scroll_to_bottom()
        return True

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        if watched is getattr(self, "prompt_input", None):
            if event.type() == QEvent.Type.InputMethod:
                self._input_composing = bool(event.preeditString())
            elif event.type() == QEvent.Type.FocusOut:
                self._input_composing = False
            if (event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and not event.modifiers() & (Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
                    and not self._input_composing):
                if not event.isAutoRepeat():
                    self._on_send_prompt()
                return True
            if (event.type() == QEvent.Type.KeyPress and event.text() == "@" and getattr(self, "_known_tables", None)):
                QTimer.singleShot(0, lambda: self._open_table_mention_menu(strip_at=True))
        if watched is getattr(self, "stop_button", None) and event.type() == QEvent.Type.EnabledChange:
            self._sync_compact_rail()
        if (
            watched is getattr(self, "target_value_label", None)
            and event.type() == QEvent.Type.Resize
            and not getattr(self, "_eliding_target", False)
        ):
            self._eliding_target = True
            try:
                self._apply_target_label_elision()
            finally:
                self._eliding_target = False
        return super().eventFilter(watched, event)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if not hasattr(self, "_heading_row"):
            return
        self._apply_narrow_layout(self.width() < 520)
        self._apply_preview_subtitle_elision()
        self._apply_target_label_elision()

    # ------------------------------------------------------------------
    # UI construction and visual roles
    # ------------------------------------------------------------------
    def _build_ui(self, *, target: str, model: str) -> None:
        root = QVBoxLayout(self)
        # Let the host request a narrow width while the current wide layout is
        # still mounted; resizeEvent then swaps to the compact arrangement.
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(_lm.SPACING_PAGE, _lm.SPACING_PAGE, _lm.SPACING_PAGE, _lm.SPACING_PAGE)
        root.setSpacing(_lm.SPACING_CARD)

        header = QFrame(self)
        header.setObjectName("dc-agent-header")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(8, 4, 8, 4)
        header_layout.setSpacing(3)

        heading_row = QHBoxLayout()
        heading_row.setContentsMargins(0, 0, 0, 0)
        heading_row.setSpacing(6)
        heading = QVBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(1)
        eyebrow = QLabel("DATA CENTER · AGENT", header)
        eyebrow.setObjectName("section-title")
        heading.addWidget(eyebrow)
        title = QLabel(header)
        title.setObjectName("dc-agent-title")
        title.setAccessibleName("Agent panel title")
        heading.addWidget(title)
        subtitle = QLabel(header)
        subtitle.setObjectName("agent-preview-subtitle")
        # The fixed mode explanation is kept to one line and elided to the
        # real rail width; its full wording stays available as a tooltip.
        subtitle.setWordWrap(False)
        subtitle.setMinimumWidth(0)
        subtitle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        heading.addWidget(subtitle)
        # 紧凑头部：装饰性眉标与说明行不常驻，说明保留在 tooltip 里
        eyebrow.hide()
        subtitle.hide()
        self.eyebrow_label = eyebrow
        self.title_label = title
        self._heading_row = heading_row
        self._preview_subtitle = subtitle
        heading_row.addLayout(heading, 1)

        self.preview_badge = QLabel(header)
        self.preview_badge.setObjectName("status-pill")
        self.preview_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_badge.setToolTip("")
        self.preview_badge.setAccessibleName("Agent mode")
        heading_row.addWidget(self.preview_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header_layout.addLayout(heading_row)

        context_grid = QGridLayout()
        context_grid.setHorizontalSpacing(6)
        context_grid.setVerticalSpacing(2)
        self.target_caption = QLabel(header)
        self.model_caption = QLabel(header)
        apply_caption(self.target_caption)
        apply_caption(self.model_caption)
        self.target_value_label = QLabel(header)
        self.model_value_label = QLabel(header)
        self.target_value_label.setObjectName("field-value")
        self.model_value_label.setObjectName("field-value")
        self.target_value_label.setProperty("singleLineElide", True)
        # Target names can be longer than the narrow rail. Keep the value to
        # one predictable line and let _apply_target_label_elision() preserve
        # the full value in the tooltip.
        self.target_value_label.setWordWrap(False)
        # 头部行内元素变化会改变标签实际宽度；宽度变了就按新宽度重新省略
        self.target_value_label.installEventFilter(self)
        self.model_value_label.setWordWrap(True)
        self._set_value_label(self.target_value_label, target, limit=180)
        self._set_value_label(self.model_value_label, model, limit=180)
        context_grid.addWidget(self.target_caption, 0, 0)
        context_grid.addWidget(self.target_value_label, 0, 1)
        context_grid.addWidget(self.model_caption, 0, 2)
        context_grid.addWidget(self.model_value_label, 0, 3)
        self.read_only_label = QLabel(header)
        self.read_only_label.setObjectName("system-chip")
        self.read_only_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.read_only_label.setToolTip("")
        context_grid.addWidget(self.read_only_label, 0, 4)
        context_grid.setColumnStretch(1, 1)
        context_grid.setColumnStretch(3, 1)
        header_layout.addLayout(context_grid)
        self._context_grid = context_grid
        self._context_widgets = (
            self.target_caption,
            self.target_value_label,
            self.model_caption,
            self.model_value_label,
            self.read_only_label,
        )

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        phase_caption = QLabel(header)
        apply_caption(phase_caption)
        self.phase_caption = phase_caption
        self.phase_label = QLabel(header)
        self.phase_label.setObjectName("status-pill")
        self.phase_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.phase_label.setToolTip("")
        phase_caption.hide()
        status_row.addWidget(phase_caption)
        status_row.addWidget(self.phase_label, 1)
        self.progress_bar = QProgressBar(header)
        self.progress_bar.setObjectName("agent-progress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("")
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setMinimumWidth(100)
        self.progress_bar.setMaximumWidth(190)
        self.progress_bar.hide()
        status_row.addWidget(self.progress_bar)
        header_layout.addLayout(status_row)
        self._status_row = status_row

        # 新建对话 / 停止并入标题行，不再单独占一行
        action_row = heading_row
        self.new_conversation_button = QPushButton(header)
        self.new_conversation_button.setObjectName("new-conversation-button")
        apply_button(self.new_conversation_button, "ghost", compact=True)
        self.new_conversation_button.clicked.connect(self._on_new_conversation)
        action_row.addWidget(self.new_conversation_button)
        self.stop_button = QPushButton(header)
        self.stop_button.setObjectName("stop-agent-button")
        apply_button(self.stop_button, "danger", compact=True)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.stop_button.setEnabled(False)
        action_row.addWidget(self.stop_button)
        root.addWidget(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("agent-panel-scroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body_scroll = scroll
        body = QWidget(scroll)
        body.setObjectName("agent-panel-body")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(6)
        self.chat = ChatView(body, sql_actions=True)
        self.chat.setMinimumHeight(140)
        self.chat.bubble_apply_sql_requested.connect(self._on_chat_bubble_apply_sql)
        self.chat.bubble_run_sql_requested.connect(self._on_chat_bubble_run_sql)
        body_layout.addWidget(self.chat, 1)

        # 紧凑单行状态 + 详情切换栏（替代原先占一整行的大按钮 + 独立状态卡片）
        self._meta_bar = QFrame(body)
        self._meta_bar.setObjectName("dc-agent-meta-bar")
        meta_row = QHBoxLayout(self._meta_bar)
        meta_row.setContentsMargins(4, 2, 4, 2)
        meta_row.setSpacing(6)
        self.result_status_label = QLabel("尚无最终结果", self._meta_bar)
        self.result_status_label.setObjectName("dc-agent-status-pill")
        self.result_status_label.setToolTip("Verification and truncation status comes from the Agent event")
        meta_row.addWidget(self.result_status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_row.addStretch(1)
        self.details_button = QPushButton("执行详情 ▾", self._meta_bar)
        self.details_button.setObjectName("dc-agent-details-toggle")
        self.details_button.setCheckable(True)
        self.details_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_button.setVisible(False)
        self.details_button.toggled.connect(self._sync_compact_rail)
        meta_row.addWidget(self.details_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self._meta_bar.hide()
        body_layout.addWidget(self._meta_bar)

        composer = QFrame(self)
        composer.setObjectName("dc-agent-composer")
        self.prompt_composer = composer
        composer_layout = QVBoxLayout(composer)
        composer_layout.setContentsMargins(10, 6, 10, 8)
        composer_layout.setSpacing(5)
        self._composer_top_slot = QHBoxLayout()
        self._composer_top_slot.setContentsMargins(0, 0, 0, 0)
        self._composer_top_slot.setSpacing(6)
        composer_layout.addLayout(self._composer_top_slot)
        prompt_caption = QLabel(composer)
        prompt_caption.setObjectName("zone-title")
        prompt_caption.hide()
        composer_layout.addWidget(prompt_caption)
        self.prompt_caption = prompt_caption
        self.prompt_input = QPlainTextEdit(composer)
        self.prompt_input.setObjectName("dc-agent-prompt-input")
        self.prompt_input.setAccessibleName("Agent prompt")
        self.prompt_input.setFrameShape(QFrame.Shape.NoFrame)
        self.prompt_input.setMinimumWidth(0)
        self.prompt_input.setMinimumHeight(46)
        self.prompt_input.setMaximumHeight(96)
        self.prompt_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.prompt_input.textChanged.connect(self._refresh_send_availability)
        self.prompt_input.installEventFilter(self)
        from ui.text_actions import install_text_actions
        install_text_actions(self.prompt_input, language=lambda: self._display_language)
        self.prompt_input.setToolTip("Enter 发送，Shift+Enter 换行")
        composer_layout.addWidget(self.prompt_input)
        prompt_actions = QHBoxLayout()
        prompt_actions.setContentsMargins(0, 0, 0, 0)
        prompt_actions.setSpacing(6)
        self._known_tables: list[str] = []
        self.mention_table_btn = QPushButton("@ 表", composer)
        self.mention_table_btn.setObjectName("dc-agent-mention-btn")
        self.mention_table_btn.setToolTip("选择表名并以 @表名 带入上下文")
        apply_button(self.mention_table_btn, "ghost", compact=True)
        self.mention_table_btn.clicked.connect(self._open_table_mention_menu)
        prompt_actions.addWidget(self.mention_table_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.template_btn = QPushButton("模板 ▾", composer)
        self.template_btn.setObjectName("dc-agent-template-btn")
        self.template_btn.setToolTip("一键套用常用 OceanBase / SQL 排查模板")
        apply_button(self.template_btn, "ghost", compact=True)
        self.template_btn.clicked.connect(self._open_template_menu)
        prompt_actions.addWidget(self.template_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._composer_bottom_slot = QHBoxLayout()
        self._composer_bottom_slot.setContentsMargins(0, 0, 0, 0)
        self._composer_bottom_slot.setSpacing(6)
        prompt_actions.addLayout(self._composer_bottom_slot, 1)
        self.send_button = QPushButton(composer)
        self.send_button.setObjectName("send-agent-prompt-button")
        self.send_button.setAccessibleName("Send Agent prompt")
        apply_button(self.send_button, "primary", compact=True)
        self.send_button.clicked.connect(self._on_send_prompt)
        prompt_actions.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignVCenter)
        composer_layout.addLayout(prompt_actions)

        conversation = QFrame(body)
        conversation.setObjectName("agent-thread-card")
        apply_surface(conversation, "card")
        conversation_layout = QVBoxLayout(conversation)
        conversation_layout.setContentsMargins(10, 8, 10, 8)
        conversation_layout.setSpacing(6)
        conversation_title = QLabel("回答流", conversation)
        conversation_title.setObjectName("zone-title")
        conversation_layout.addWidget(conversation_title)
        self.conversation_title = conversation_title

        reasoning_caption = QLabel("思考摘要 · 仅显示模型明确提供的摘要/增量", conversation)
        reasoning_caption.setObjectName("agent-channel-caption")
        reasoning_caption.setWordWrap(True)
        conversation_layout.addWidget(reasoning_caption)
        self.reasoning_caption = reasoning_caption
        self.reasoning_view = self._make_readonly_view(
            conversation,
            "reasoning-summary-view",
            minimum_height=56,
            maximum_height=160,
        )
        conversation_layout.addWidget(self.reasoning_view)
        self.reasoning_summary_view = self.reasoning_view

        answer_caption = QLabel("正文回答 · 已验证 / 推断 / 截断范围由事件明确标记", conversation)
        answer_caption.setObjectName("agent-channel-caption")
        answer_caption.setWordWrap(True)
        conversation_layout.addWidget(answer_caption)
        self.answer_caption = answer_caption
        self.answer_view = self._make_readonly_view(
            conversation,
            "agent-answer-view",
            minimum_height=96,
            maximum_height=240,
        )
        self.answer_view.hide()
        self.text_view = self.answer_view
        # 紧凑侧栏：没有任何内容时的一句上手提示（默认隐藏，独立面板不显示）
        self.compact_hint = QLabel(body)
        self.compact_hint.setObjectName("field-hint")
        self.compact_hint.setWordWrap(True)
        self.compact_hint.hide()
        body_layout.addWidget(self.compact_hint)
        body_layout.addWidget(conversation)
        self._conversation_card = conversation

        evidence = QFrame(body)
        evidence.setObjectName("agent-context-card")
        apply_surface(evidence, "card")
        evidence_layout = QVBoxLayout(evidence)
        evidence_layout.setContentsMargins(14, 12, 14, 12)
        evidence_layout.setSpacing(8)
        evidence_title = QLabel("工具证据", evidence)
        evidence_title.setObjectName("zone-title")
        evidence_layout.addWidget(evidence_title)
        self.evidence_title = evidence_title
        self.evidence_view = self._make_readonly_view(
            evidence,
            "agent-evidence-view",
            minimum_height=68,
            maximum_height=180,
        )
        evidence_layout.addWidget(self.evidence_view)

        sql_row = QHBoxLayout()
        sql_caption = QLabel("已查 SQL", evidence)
        apply_caption(sql_caption)
        sql_row.addWidget(sql_caption)
        self.sql_caption = sql_caption
        sql_row.addStretch(1)
        self.copy_sql_button = QPushButton("复制 SQL", evidence)
        self.copy_sql_button.setObjectName("copy-sql-button")
        apply_button(self.copy_sql_button, "secondary", compact=True)
        self.copy_sql_button.clicked.connect(self._on_copy_sql)
        sql_row.addWidget(self.copy_sql_button)
        self.put_sql_button = QPushButton("应用到编辑器", evidence)
        self.put_sql_button.setObjectName("put-sql-button")
        apply_button(self.put_sql_button, "secondary", compact=True)
        self.put_sql_button.clicked.connect(self._on_put_sql)
        sql_row.addWidget(self.put_sql_button)
        evidence_layout.addLayout(sql_row)
        self.sql_view = self._make_readonly_view(
            evidence,
            "agent-sql-view",
            minimum_height=58,
            maximum_height=160,
        )
        evidence_layout.addWidget(self.sql_view)
        self.query_id_label = QLabel("query_id：—", evidence)
        self.query_id_label.setObjectName("agent-query-id")
        self.query_id_label.setWordWrap(True)
        self.query_id_label.setToolTip("Query IDs returned by read-only tools")
        evidence_layout.addWidget(self.query_id_label)

        result_caption = QLabel("结果预览", evidence)
        result_caption.setObjectName("agent-channel-caption")
        evidence_layout.addWidget(result_caption)
        self.result_caption = result_caption
        self.result_preview_view = self._make_readonly_view(
            evidence,
            "agent-result-preview-view",
            minimum_height=80,
            maximum_height=220,
        )
        evidence_layout.addWidget(self.result_preview_view)
        body_layout.addWidget(evidence)
        self._evidence_card = evidence

        scroll.setWidget(body)
        root.addWidget(scroll, 1)
        root.addWidget(composer, 0)

        # Compatibility aliases keep existing workbench actions stable.
        self.target_label = self.target_value_label
        self.model_label = self.model_value_label
        self.stop_btn = self.stop_button
        self.copy_sql_btn = self.copy_sql_button
        self.put_sql_btn = self.put_sql_button
        self.new_conversation_btn = self.new_conversation_button
        self.prompt_edit = self.prompt_input
        self.send_btn = self.send_button
        self.result_view = self.result_preview_view

    def _apply_narrow_layout(self, narrow: bool) -> None:
        """Keep the panel usable at the shared 340px right-rail width."""

        narrow = bool(narrow)
        if self._narrow_mode == narrow:
            return
        self._narrow_mode = narrow

        self._heading_row.setDirection(QBoxLayout.Direction.LeftToRight)
        self._status_row.setDirection(QBoxLayout.Direction.LeftToRight)
        self._preview_subtitle.setMaximumWidth(320 if narrow else 16777215)

        for widget in self._context_widgets:
            self._context_grid.removeWidget(widget)
        if narrow:
            self._context_grid.addWidget(self.target_caption, 0, 0)
            self._context_grid.addWidget(self.target_value_label, 0, 1)
            self._context_grid.addWidget(self.model_caption, 1, 0)
            self._context_grid.addWidget(self.model_value_label, 1, 1)
            self._context_grid.addWidget(self.read_only_label, 2, 0, 1, 2)
            self._context_grid.setColumnStretch(0, 0)
            self._context_grid.setColumnStretch(1, 1)
            self.target_value_label.setMaximumWidth(16777215)
            self.model_value_label.setMaximumWidth(16777215)
        else:
            self._context_grid.addWidget(self.target_caption, 0, 0)
            self._context_grid.addWidget(self.target_value_label, 0, 1)
            self._context_grid.addWidget(self.model_caption, 0, 2)
            self._context_grid.addWidget(self.model_value_label, 0, 3)
            self._context_grid.addWidget(self.read_only_label, 0, 4)
            self._context_grid.setColumnStretch(1, 1)
            self._context_grid.setColumnStretch(2, 0)
            self._context_grid.setColumnStretch(3, 1)
            self.target_value_label.setMaximumWidth(16777215)
            self.model_value_label.setMaximumWidth(16777215)
        self.prompt_input.setMinimumHeight(44 if narrow else 52)
        self.prompt_input.setMaximumHeight(88 if narrow else 104)
        self._context_grid.invalidate()
        self.updateGeometry()
        self._apply_preview_subtitle_elision()
        self._apply_target_label_elision()

    def _apply_preview_subtitle_elision(self) -> None:
        """Fit fixed mode copy to one line without losing its full wording."""

        label = getattr(self, "_preview_subtitle", None)
        if label is None:
            return
        full_text = str(label.property("fullCopy") or label.toolTip() or label.text())
        width = label.contentsRect().width()
        if width <= 0:
            label.setText(full_text)
            label.setToolTip(full_text)
            return
        rendered = label.fontMetrics().elidedText(
            full_text,
            Qt.TextElideMode.ElideRight,
            width,
        )
        if label.text() != rendered:
            label.setText(rendered)
            label.updateGeometry()
        if label.toolTip() != full_text:
            label.setToolTip(full_text)

    def _apply_target_label_elision(self) -> None:
        """Fit the fixed target to one line while retaining its full tooltip."""

        label = getattr(self, "target_value_label", None)
        if label is None:
            return
        full_text = label.property("fullValueText") or label.toolTip() or label.text() or "—"
        full_text = str(full_text)
        width = label.contentsRect().width()
        if width <= 0:
            label.setToolTip(full_text)
            return
        rendered = label.fontMetrics().elidedText(
            full_text,
            Qt.TextElideMode.ElideRight,
            width,
        )
        if label.text() != rendered:
            label.setText(rendered)
        label.setToolTip(full_text)

    # ------------------------------------------------------------------
    # 嵌入式紧凑侧栏（数据中心右栏）
    # ------------------------------------------------------------------
    def set_compact_rail(self, enabled: bool) -> None:
        """DBX 式侧栏：隐藏重复的目标/模型与说明文字，各块只在有内容时出现。"""
        self._compact_rail = bool(enabled)
        if not self._compact_rail:
            self.chat.show()
        if self._compact_rail:
            # 侧栏宽度有限：去掉外边距，允许内容随栏宽收缩，不被右侧截断
            self.layout().setContentsMargins(0, 4, 0, 0)
            self.setMinimumWidth(0)
            self.prompt_input.setMinimumWidth(0)
        if self._compact_rail and not getattr(self, "_compact_rail_wired", False):
            self._compact_rail_wired = True
            for view in (self.reasoning_view, self.evidence_view, self.sql_view, self.result_preview_view):
                view.textChanged.connect(self._sync_compact_rail)
            self.stop_button.installEventFilter(self)
        zh = getattr(self, "_display_language", "zh") == "zh"
        self.compact_hint.setText(
            "在下方用中文描述要查的数据，例如“本月每天的订单数”。"
            "Agent 会先看表结构，再只读执行并给出结论；生成的 SQL 可一键放入编辑器。"
            if zh else
            "Describe the data you need below. The Agent reads the schema, runs read-only SQL, "
            "and summarizes; generated SQL can be applied to the editor."
        )
        self._sync_compact_rail()

    def _sync_compact_rail(self, *_args) -> None:
        if not getattr(self, "_compact_rail", False):
            return
        has = lambda view: bool(view.toPlainText().strip())  # noqa: E731
        reasoning = has(self.reasoning_view)
        answer = bool(self._channels["answer"].value.strip())
        sql, preview, evidence = has(self.sql_view), has(self.result_preview_view), has(self.evidence_view)
        running = self.stop_button.isEnabled()
        self.stop_button.setVisible(running)
        for widget in self._context_widgets:
            widget.setVisible(False)
        self.phase_label.setVisible(running)
        for caption in (self.conversation_title, self.reasoning_caption, self.answer_caption,
                        self.evidence_title, self.query_id_label):
            caption.setVisible(False)
        self.reasoning_view.setVisible(reasoning)
        self.answer_view.hide()
        self.result_status_label.setVisible(answer or running)
        self._conversation_card.setVisible(reasoning or answer or running)
        self.evidence_view.setVisible(evidence)
        for widget in (self.sql_caption, self.copy_sql_button, self.put_sql_button, self.sql_view):
            widget.setVisible(sql)
        self.result_caption.setVisible(preview)
        self.result_preview_view.setVisible(preview)
        self._evidence_card.setVisible(sql or preview or evidence)
        self.compact_hint.setVisible(not (reasoning or answer or running or sql or preview or evidence))
        self.chat.setVisible(self.chat.has_items() or running)
        self.answer_view.hide()
        expanded = self.details_button.isChecked()
        has_details = reasoning or sql or preview or evidence
        self.details_button.setVisible(has_details)
        zh = getattr(self, "_display_language", "zh") == "zh"
        self.details_button.setText(("收起详情 ▴" if expanded else "执行详情 ▾") if zh else ("Hide details ▴" if expanded else "Details ▾"))
        self.reasoning_view.setVisible(reasoning and expanded)
        self._conversation_card.setVisible(reasoning and expanded)
        self.result_status_label.setVisible(bool(self._terminal_seen or self._first_query_failure))
        self._meta_bar.setVisible(bool(self._terminal_seen) or has_details)
        self._evidence_card.setVisible(expanded and (sql or preview or evidence))
        self.compact_hint.setVisible(not self.chat.has_items() and not running)

    @staticmethod
    def _make_readonly_view(parent: QWidget, object_name: str, *, minimum_height: int, maximum_height: int) -> QPlainTextEdit:
        view = QPlainTextEdit(parent)
        view.setObjectName(object_name)
        view.setReadOnly(True)
        view.setUndoRedoEnabled(False)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        view.setMinimumHeight(minimum_height)
        view.setMaximumHeight(maximum_height)
        view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        view.setProperty("readOnlyField", True)
        view.setPlaceholderText("Waiting for events…")
        return view

    def _apply_theme_roles(self) -> None:
        """Use the existing theme and design-system roles without global QSS."""

        palette = ThemeManager.instance().palette("calm")
        self.setProperty("themeId", "calm")
        self.setProperty("reducedMotion", not self._motion_is_enabled)
        self.setToolTip("")
        # Standalone previews may not have the application stylesheet.  Read
        # semantic tokens for a restrained fallback palette only.
        if not QApplication.instance().styleSheet():
            self.setStyleSheet(
                "QWidget#data-center-agent-panel { background: %s; color: %s; }"
                " QProgressBar#agent-progress { border: 1px solid %s; border-radius: 5px;"
                " text-align: center; background: %s; color: %s; }"
                " QProgressBar#agent-progress::chunk { background: %s; border-radius: 4px; }"
                % (
                    palette.get("APP_BG", _lm.APP_BG),
                    palette.get("TEXT", _lm.TEXT),
                    palette.get("BORDER", _lm.BORDER),
                    palette.get("SURFACE_SOFT", _lm.SURFACE_SOFT),
                    palette.get("TEXT_MUTED", _lm.TEXT_MUTED),
                    palette.get("PRIMARY", _lm.PRIMARY),
                )
            )

    @staticmethod
    def _set_value_label(label: QLabel, value: Any, *, limit: int) -> None:
        text = _bounded_label(value, limit)
        text = text or "—"
        label.setProperty("fullValueText", str(value or "—"))
        label.setText(text)
        label.setToolTip(str(value or "—"))
        if label.property("singleLineElide"):
            width = label.contentsRect().width()
            if width > 0:
                label.setText(
                    label.fontMetrics().elidedText(
                        text,
                        Qt.TextElideMode.ElideRight,
                        width,
                    )
                )

    def _copy(self, zh: str, en: str) -> str:
        return zh if self._display_language == "zh" else en

    # ------------------------------------------------------------------
    # Event queue and filtering
    # ------------------------------------------------------------------
    @pyqtSlot(object)
    def _consume_signal_event(self, value: Any) -> None:
        if isinstance(value, _QueuedEvent):
            self._consume_queued_event(value)
        elif isinstance(value, AgentEvent):
            self._consume_queued_event(_QueuedEvent(value, self._binding_generation))

    @pyqtSlot(object)
    def _consume_queued_event(self, queued: Any) -> None:
        if self._disposed:
            return
        if isinstance(queued, _QueuedEvent):
            event, generation = queued.event, queued.generation
        elif isinstance(queued, AgentEvent):
            event, generation = queued, self._binding_generation
        else:
            return
        if generation != self._binding_generation:
            return
        if self._terminal_seen is not None:
            return
        if str(event.run_id) != self._run_id or str(event.tab_id) != self._tab_id:
            return
        try:
            sequence = int(event.sequence)
        except (TypeError, ValueError):
            return
        if sequence <= self._last_sequence:
            return
        self._last_sequence = sequence
        self._handle_event(event)

    def _handle_event(self, event: AgentEvent) -> None:
        event_type = _event_name(event.event_type)
        payload = dict(event.payload or {})
        reason = str(payload.get("failure_reason") or "").strip()
        if reason:
            self._failure_reason = reason
        self._progress_from_payload(payload)
        if event_type in _REASONING_EVENTS:
            # Only the explicit fields are accepted.  No generic payload scan
            # can accidentally surface hidden model chain-of-thought.
            text = payload.get("text") if "text" in payload else payload.get("reasoning_summary")
            self._append_channel("reasoning", text, self.reasoning_view)
            self._set_phase("已收到明确提供的摘要", "Provider summary received")
            return
        if event_type in _TEXT_EVENTS:
            from tools.agent_core.text_protocol import visible_model_text
            self._turn_text = (self._turn_text + str(payload.get("text") or ""))[:512_000]
            shown = visible_model_text(self._turn_text, streaming=True)
            self._replace_answer(self._turn_prefix + shown)
            self._set_phase("正在生成回答…", "Generating answer…")
            return
        if event_type in _TOOL_EVENTS:
            self._handle_tool_event(event_type, payload)
            return

        if event_type == "run_started":
            from tools.agent_diag import log_agent_event, log_file_path
            log_agent_event('dc_run_started', log=log_file_path())
            status = payload.get("status") or ("准备中" if self._display_language == "zh" else "Preparing")
            status = _bounded_label(status, 100)
            self._set_phase(f"运行开始 · {status}", f"Run started · {status}")
            return
        if event_type == "turn_started":
            self._turn_prefix = self._channels["answer"].value
            if self._turn_prefix:
                self._turn_prefix += "\n\n"
            self._turn_text = ""
            turn = payload.get("turn_index")
            if str(turn).isdigit():
                self._set_phase(f"模型处理中 · 第 {int(turn) + 1} 轮", f"Model turn {int(turn) + 1}")
            else:
                self._set_phase("模型处理中", "Model is processing")
            return
        if event_type == "budget":
            worker_notice = _query_worker_notice(payload)
            if worker_notice == "pending":
                self._set_phase("已检测到查询 worker 尚未完成", "Query worker completion is still pending")
            elif worker_notice == "unverified":
                self._set_phase("无法确认查询 worker 已完成", "Could not verify query worker completion")
            else:
                self._set_phase("预算状态已更新", "Budget status updated")
            return
        if event_type == "needs_clarification":
            self._append_channel(
                "answer",
                payload.get("question") or payload.get("text") or self._copy("需要澄清", "Clarification is needed"),
                self.answer_view,
            )
            self._terminal_seen = event_type
            self._active = False
            self._set_cancel_pending(False)
            self.stop_button.setEnabled(False)
            self._set_phase("等待澄清", "Waiting for clarification")
            self._set_result_status("需要澄清", "warning", "Clarification needed")
            return
        if event_type == "final":
            self._handle_final(payload)
            return
        if event_type == "cancelled":
            self._terminal_seen = event_type
            self._active = False
            self._stop_was_requested = False
            self._set_cancel_pending(False)
            self.stop_button.setEnabled(False)
            reason = str(payload.get("reason") or payload.get("error") or "").strip()
            timed_out = "timeout" in reason.lower() or str(payload.get("status") or "").lower() == "timeout"
            phase = "已超时取消" if timed_out else "已取消"
            phase_en = "Cancelled after timeout" if timed_out else "Cancelled"
            if reason:
                phase += f" · {_bounded_label(reason, 100)}"
                phase_en += f" · {_bounded_label(reason, 100)}"
            worker_notice = _query_worker_notice(payload)
            if worker_notice == "pending":
                phase += " · 本轮终止时查询 worker 尚未完成"
                phase_en += " · query worker was unfinished when this run terminated"
            elif worker_notice == "unverified":
                phase += " · 本轮终止时无法确认查询 worker 已完成"
                phase_en += " · worker completion was unverified at run termination"
            self._set_phase(phase, phase_en)
            self._set_result_status(phase, "warning", phase_en)
            return
        if event_type == "failed":
            self._terminal_seen = event_type
            self._active = False
            self._set_cancel_pending(False)
            self.stop_button.setEnabled(False)
            error = payload.get("error") or payload.get("message") or self._copy("执行失败", "Execution failed")
            if error == "MODEL_RESPONSE_INTERRUPTED":
                from tools.agent_core.text_protocol import visible_model_text

                partial = visible_model_text(str(payload.get("text") or ""))
                if partial:
                    self._replace_answer(partial)
                limited = payload.get("finish_reason") == "content_filter"
                label = "回答受模型限制" if limited else "回答中断"
                label_en = "Answer limited by the model" if limited else "Answer interrupted"
                if payload.get("query_ids"):
                    label += " · 查询证据已保留"
                    label_en += " · query evidence kept"
                self._set_phase(label, label_en)
                self._set_result_status(label, "warning", label_en)
                self._append_channel("evidence", f"{error}\n", self.evidence_view)
                self._refresh_send_availability()
                return
            if error == "REPEATED_QUERY_FAILURE":
                self._set_phase("已停止重复查询", "Stopped repeated query")
                error = self._copy("相同查询继续失败，本轮已停止。", "The repeated query failed and this run was stopped.")
            else:
                self._set_phase("执行失败", "Execution failed")
            self._append_channel(
                "evidence",
                (f"失败：{_bounded_label(error, 240)}\n" if self._display_language == "zh" else
                 f"Failure: {_bounded_label(error, 240)}\n"),
                self.evidence_view,
            )
            if not self._show_query_failure():
                self._set_result_status("失败项已标记", "danger", "Failure recorded")
            self._refresh_send_availability()
            return
        if event_type == "budget_exhausted":
            self._terminal_seen = event_type
            self._active = False
            self._set_cancel_pending(False)
            self.stop_button.setEnabled(False)
            reason = _bounded_label(payload.get("reason") or "budget", 100)
            phase = f"预算耗尽 · {reason}"
            phase_en = f"Budget exhausted · {reason}"
            worker_notice = _query_worker_notice(payload)
            if worker_notice == "pending":
                phase += " · 本轮终止时查询 worker 尚未完成"
                phase_en += " · query worker was unfinished when this run terminated"
            elif worker_notice == "unverified":
                phase += " · 本轮终止时无法确认查询 worker 已完成"
                phase_en += " · worker completion was unverified at run termination"
            self._set_phase(phase, phase_en)
            if reason == "time" or not self._show_query_failure():
                self._set_result_status(phase, "warning", phase_en)

    def _handle_final(self, payload: Mapping[str, Any]) -> None:
        # A stop request remains pending until the runner confirms cancellation;
        # a late final event must never claim success after cancellation.
        if self._stop_was_requested or self._is_cancel_pending:
            self._set_phase("停止请求已发送，等待取消确认…", "Stop requested; waiting for cancellation confirmation…")
            self._set_result_status("取消待确认", "warning", "Cancellation pending")
            return
        reasoning_summary = payload.get("reasoning_summary")
        if reasoning_summary:
            self._append_reasoning_summary(reasoning_summary)
        final_text = payload.get("text") if "text" in payload else payload.get("answer")
        if final_text:
            from tools.agent_core.text_protocol import visible_model_text
            shown = visible_model_text(str(final_text))
            if not shown and self._failure_reason:
                shown = empty_answer_text(self._failure_reason, self._display_language)
            if shown:
                self._replace_answer(shown)
        elif self._failure_reason:
            self._replace_answer(empty_answer_text(self._failure_reason, self._display_language))
        raw_query_ids = payload.get("query_ids")
        query_ids = {str(item) for item in raw_query_ids if item} if isinstance(raw_query_ids, (list, tuple)) else set()
        status = payload.get("verification_status")
        verified_now = len(query_ids) == 1 and status == "verified" and payload.get("answer_source") == "host_count"
        if not query_ids:
            self._publish_unverified_sql()
        self._active = False
        self._terminal_seen = "final"
        self.stop_button.setEnabled(False)
        if verified_now:
            label = "已完成 · 已核对查询计数"
            label_en = "Completed · query count verified"
            count_result = self._count_results.get(next(iter(query_ids)))
            if count_result is not None:
                count_zh, count_en = self._count_labels(*count_result)
                label += f" · {count_zh}"
                label_en += f" · {count_en}"
        elif status == "partial":
            label = "已完成 · 部分查询有结果"
            label_en = "Completed · partial query results"
        elif query_ids:
            label = "查询已执行，可查看结果"
            label_en = "Query executed · results available"
        elif payload.get("inferred") is True or status == "inferred":
            label = "已完成 · 含推断"
            label_en = "Completed · includes inference"
        else:
            label = "已完成 · 未验证"
            label_en = "Completed · unverified"
        if payload.get("truncated") or self._any_channel_truncated():
            label += " · 显示有截断"
            label_en += " · display truncated"
        self._set_phase("已完成", "Completed")
        if query_ids or not self._show_query_failure():
            self._set_result_status(label, "success" if verified_now else "warning", label_en)
        self._refresh_send_availability()

    def _record_sql(self, raw_sql: str) -> None:
        formatted = format_sql_with_semicolons(raw_sql)
        if not formatted:
            return
        key = normalize_sql_text(formatted, comparison=True)
        if not key or key in self._seen_sql_keys:
            return
        self._seen_sql_keys.add(key)
        prefix = "\n" if self._channels["sql"].value.strip() else ""
        self._append_channel("sql", prefix + formatted + "\n", self.sql_view)

    def _publish_unverified_sql(self) -> None:
        """查询没有成功结果时，仍把 SQL 显示出来并允许放进编辑器。"""

        answer = self._channels["answer"].value.strip()
        sql = self._channels["sql"].value.strip()
        if not sql:
            candidate = format_sql_with_semicolons(_first_select(answer))
            if candidate:
                self._record_sql(candidate)
                sql = self._channels["sql"].value.strip()
        if not sql:
            return
        if _has_sql_fence(answer) or sql in answer:
            return
        formatted_sql = format_sql_with_semicolons(sql)
        if not formatted_sql:
            return
        note = (
            "没有查到数据，生成的 SQL 如下（可点击「执行详情」应用到编辑器）：\n\n```sql\n" + formatted_sql + "\n```"
            if self._display_language == "zh" else
            "No rows were returned. Generated SQL:\n\n```sql\n" + formatted_sql + "\n```"
        )
        if answer:
            self._append_channel("answer", "\n\n" + note, self.answer_view)
        else:
            self._replace_answer(note)

    def _append_reasoning_summary(self, summary: Any) -> None:
        """Append a final summary only when it adds information to deltas."""

        text = str(summary or "")
        if not text:
            return
        current = self._channels["reasoning"].value
        if not current:
            self._append_channel("reasoning", text, self.reasoning_view)
            return
        if text == current or text in current:
            return
        if text.startswith(current):
            self._append_channel("reasoning", text[len(current):], self.reasoning_view)
            return
        self._append_channel("reasoning", "\n" + text, self.reasoning_view)

    @staticmethod
    def _summarize_tool_args(payload: Mapping[str, Any]) -> str:
        from tools.app_logging import redact_text
        args = payload.get("arguments")
        if not isinstance(args, Mapping):
            return ""
        sensitive = ("password", "passwd", "secret", "token", "auth", "credential", "key_file", "private")
        parts: list[str] = []
        for key in ("sql", "query", "statement", "query_text"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                one_line = " ".join(val.split())
                parts.append(f"sql={_bounded_label(redact_text(one_line), 90)}")
                break
        for key in (
            "object_id", "table_name", "table", "keyword", "pattern",
            "schema", "owner", "object_name", "name", "object_type",
            "operation", "collection", "key", "row_limit",
        ):
            if key not in args:
                continue
            if any(bad in key.lower() for bad in sensitive):
                continue
            val = args.get(key)
            if val is None or val == "":
                continue
            text = _bounded_label(redact_text(str(val)), 48)
            parts.append(f"{key}={text}")
            if len(parts) >= 3:
                break
        return ", ".join(parts)

    @staticmethod
    def _failure_labels(payload: Mapping[str, Any]) -> tuple[str, str]:
        limits = payload.get("limits")
        stage = payload.get("failure_stage") or (limits.get("failure_stage") if isinstance(limits, Mapping) else None)
        return {
            "arguments": ("参数校验", "Arguments"),
            "sql_policy": ("SQL 校验", "SQL validation"),
            "connection": ("连接", "Connection"),
            "driver": ("驱动执行", "Driver"),
            "projection": ("结果投影", "Projection"),
        }.get(str(stage or ""), ("阶段未知", "Unknown stage"))

    def _show_query_failure(self) -> bool:
        if self._first_query_failure is None:
            return False
        zh, en, _ = self._first_query_failure
        self._set_result_status(zh, "danger", en)
        return True

    @staticmethod
    def _count_labels(count: int, counts_rows: bool) -> tuple[str, str]:
        if counts_rows:
            return f"匹配记录数 {count}", f"{count} matching records"
        return f"聚合计数 {count}", f"Aggregate count {count}"

    @staticmethod
    def _summarize_tool_outcome(payload: Mapping[str, Any], *, zh: bool) -> str:
        from tools.app_logging import redact_text
        ok = bool(payload.get("ok", True))
        code = str(payload.get("code") or payload.get("error_code") or "").strip()
        preview = payload.get("result_preview") if "result_preview" in payload else payload.get("data")
        if ok:
            if isinstance(preview, Mapping):
                count = preview.get("count_value")
                if type(count) is int and count >= 0:
                    return DataCenterAgentPanel._count_labels(count, preview.get("count_kind") == "rows")[0 if zh else 1]
                if "row_count" in preview:
                    return f"返回 {preview.get('row_count')} 行" if zh else f"{preview.get('row_count')} rows"
                if isinstance(preview.get("rows"), list):
                    return f"返回 {len(preview['rows'])} 行" if zh else f"{len(preview['rows'])} rows"
                if isinstance(preview.get("objects"), list):
                    return f"命中 {len(preview['objects'])} 个对象" if zh else f"{len(preview['objects'])} objects"
                field_list = preview.get("columns") if isinstance(preview.get("columns"), list) else preview.get("fields")
                if isinstance(field_list, list):
                    return f"{len(field_list)} 个字段" if zh else f"{len(field_list)} columns"
            return "成功" if zh else "ok"
        reason = ""
        if isinstance(preview, Mapping):
            reason = str(preview.get("message") or preview.get("error") or "").strip()
        elif isinstance(preview, str):
            reason = preview.strip()
        if not reason:
            reason = str(payload.get("message") or payload.get("error") or "").strip()
        tag = f"[{code}]" if code else ""
        stage = DataCenterAgentPanel._failure_labels(payload)[0 if zh else 1]
        head = f"{'失败' if zh else 'failed'} · {stage}" + (f" {tag}" if tag else "")
        if reason:
            return f"{head}: {_bounded_label(redact_text(reason), 120)}"
        return head

    def _handle_tool_event(self, event_type: str, payload: Mapping[str, Any]) -> None:
        name = _bounded_label(payload.get("name") or self._copy("工具", "tool"), 100)
        data_query = name in {"query_readonly", "redis_read", "mongo_read"}
        call_id = str(payload.get("call_id") or payload.get("id") or "")
        timing_key = call_id or f"anon:{name}:{self._tool_step_seq}"
        now = time.monotonic()
        sql = self._extract_sql(payload)
        if sql:
            if name not in {"redis_read", "mongo_read"}:
                self._record_sql(sql)
            else:
                self._append_channel("sql", sql.rstrip() + "\n", self.sql_view)
        if event_type in {"tool_call", "tool_started"}:
            if timing_key not in self._tool_timings:
                self._tool_step_seq += 1
                self._tool_timings[timing_key] = (
                    self._tool_step_seq,
                    now,
                    name,
                    self._summarize_tool_args(payload),
                )
            else:
                step_no, started_at, old_name, old_summary = self._tool_timings[timing_key]
                if not old_summary:
                    self._tool_timings[timing_key] = (
                        step_no,
                        started_at,
                        old_name or name,
                        self._summarize_tool_args(payload),
                    )
        elapsed_s: float | None = None
        hide_failure_row = False
        if event_type == "tool_result":
            entry = self._tool_timings.pop(timing_key, None)
            if entry is not None:
                step_no, started_at, rec_name, arg_summary = entry
                elapsed_ms = max(0, int((now - started_at) * 1000))
                elapsed_s = elapsed_ms / 1000.0
                tool_name = rec_name or name
            else:
                self._tool_step_seq += 1
                step_no = self._tool_step_seq
                elapsed_ms = 0
                tool_name = name
                arg_summary = self._summarize_tool_args(payload)
            zh = self._display_language == "zh"
            outcome_text = self._summarize_tool_outcome(payload, zh=zh)
            arg_part = f" ({arg_summary})" if arg_summary else ""
            time_part = f" · {elapsed_ms}ms" if elapsed_ms > 0 else ""
            timeline_line = f"[{step_no}] {tool_name}{arg_part} → {outcome_text}{time_part}"
            self._append_channel("evidence", timeline_line + "\n", self.evidence_view)
            code = str(payload.get("code") or "UNKNOWN")
            if (data_query or name in {"search_objects", "describe_object"}) and payload.get("ok") is False:
                if self._first_query_failure is None and code not in {
                    "CANCELLED", "STALE_GENERATION", "STALE_RESULT", "REPEATED_QUERY_BLOCKED",
                } and not payload.get("reused"):
                    stage_zh, stage_en = self._failure_labels(payload)
                    title_zh, title_en = (
                        ("只读查询失败", "Read-only query failed") if data_query else
                        ("元数据读取失败", "Metadata read failed")
                    )
                    self._first_query_failure = (
                        f"{title_zh} · {stage_zh} · {code}",
                        f"{title_en} · {stage_en} · {code}",
                        outcome_text,
                    )
                    self._show_query_failure()
                else:
                    hide_failure_row = code == "REPEATED_QUERY_BLOCKED"
        state = ("ok" if payload.get("ok", True) else "failed") if event_type == "tool_result" else "running"
        row = self._tool_rows.get(call_id) if call_id else None
        if row is None:
            row = self._ensure_chat_answer().add_tool(name, state=state, seconds=elapsed_s, call_id=call_id)
            if call_id:
                self._tool_rows[call_id] = row
        else:
            row.set_state(state, seconds=elapsed_s)
        if hide_failure_row:
            row.hide()
        self._sync_compact_rail()
        self.chat.note_activity()
        if event_type == "tool_call":
            self._set_phase(f"已请求工具 · {name}", f"Tool requested · {name}")
            return
        if event_type == "tool_started":
            self._set_phase(f"工具查询中 · {name}", f"Tool running · {name}")
            return

        query_id = payload.get("query_id") or payload.get("queryId")
        evidence_id = payload.get("evidence_id") or payload.get("evidenceId")
        query_ids = payload.get("query_ids")
        evidence_ids = payload.get("evidence_ids")
        ids = [query_id]
        if isinstance(query_ids, (list, tuple)):
            ids.extend(query_ids)
        if data_query and payload.get("ok") is True:
            for item in ids:
                self._remember_id(self._query_ids, item)
        ids = [evidence_id]
        if isinstance(evidence_ids, (list, tuple)):
            ids.extend(evidence_ids)
        for item in ids:
            self._remember_id(self._evidence_ids, item)
        preview = payload.get("result_preview") if "result_preview" in payload else payload.get("data")
        if data_query and payload.get("ok") is True and query_id and isinstance(preview, Mapping):
            count = preview.get("count_value")
            if type(count) is int and count >= 0:
                self._count_results[str(query_id)] = (count, preview.get("count_kind") == "rows")
        if preview is not None:
            self._append_channel("result", self._safe_preview(preview) + "\n", self.result_preview_view)
        self._refresh_query_label()
        self._set_phase("已收到工具结果", "Tool result received")

    @staticmethod
    def _extract_sql(payload: Mapping[str, Any]) -> str:
        keys = ("sql", "query", "statement", "query_text")
        for source in (payload, payload.get("arguments"), payload.get("data")):
            if not isinstance(source, Mapping):
                continue
            for key in keys:
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    @staticmethod
    def _safe_preview(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, default=str)
        except Exception:
            return str(value)

    @staticmethod
    def _remember_id(bucket: list[str], value: Any) -> None:
        if value is None:
            return
        text = str(value).strip()
        if text and text not in bucket:
            bucket.append(text)

    # ------------------------------------------------------------------
    # Display and actions
    # ------------------------------------------------------------------
    def bind_run_target_lineage(self, lineage: object) -> None:
        """Bind an immutable target lineage snapshot to the current run's bubble and SQL channel."""
        self._active_target_lineage = lineage
        self._channel_sql_lineage = lineage
        bubble = self._chat_answer
        if bubble is not None and bubble.message_id:
            self._bubble_lineages[bubble.message_id] = lineage
            label = str(getattr(lineage, "target_label", "") or "")
            if label and hasattr(bubble, "set_target_lineage"):
                bubble.set_target_lineage(label, stale=False)

    def sync_bubble_target_lineage(self, active_scope_key: tuple | None) -> None:
        """Mark historical bubbles belonging to a different DB/Schema target as stale."""
        for msg_id, lineage in list(self._bubble_lineages.items()):
            bubble = self.chat.bubble(msg_id)
            if bubble is None:
                self._bubble_lineages.pop(msg_id, None)
                continue
            conn_id = str(getattr(lineage, "connection_id", "") or "")
            label = str(getattr(lineage, "target_label", "") or "")
            scope_fn = getattr(lineage, "scope_key", None)
            bubble_scope = scope_fn() if callable(scope_fn) else None
            is_stale = bool(conn_id) and (active_scope_key is None or bubble_scope != active_scope_key)
            if hasattr(bubble, "set_target_lineage"):
                bubble.set_target_lineage(label, stale=is_stale)

    def _ensure_chat_answer(self) -> MessageBubble:
        if self._chat_answer is None:
            bubble = self.chat.append_message({"id": uuid.uuid4().hex, "role": "assistant", "status": "pending"})
            bubble.markdown.set_plain_text(self._copy("正在处理…", "Working…"))
            bubble.error_card.retry_btn.hide()
            bubble.copy_error_requested.connect(QApplication.clipboard().setText)
            if self._active_target_lineage is not None and bubble.message_id:
                self._bubble_lineages[bubble.message_id] = self._active_target_lineage
                label = str(getattr(self._active_target_lineage, "target_label", "") or "")
                if label and hasattr(bubble, "set_target_lineage"):
                    bubble.set_target_lineage(label, stale=False)
            self._chat_answer = bubble
        return self._chat_answer

    def _paint_chat_answer(self, *, markdown: bool) -> None:
        body = self._channels["answer"].display
        bubble = self._ensure_chat_answer()
        prev_rendered = getattr(self, "_rendered_answer_text", "")
        if markdown and self._failure_reason and self._terminal_seen in {"final", "failed"}:
            bubble.show_error(empty_answer_text(self._failure_reason, self._display_language),
                              self._copy("可以换一种问法。", "Try rephrasing your question."))
            self._rendered_answer_text = ""
        elif markdown:
            if not body:
                bubble.markdown.set_plain_text("")
            bubble.mark_complete(_normalize_sql_fences(body) if body else body)
            self._rendered_answer_text = body
        else:
            if prev_rendered and body.startswith(prev_rendered):
                delta = body[len(prev_rendered):]
                if delta:
                    bubble.append_stream_delta(delta)
            else:
                bubble.markdown.set_plain_text(body)
            self._rendered_answer_text = body
        self._sync_compact_rail()
        self.chat.note_activity()

    def _replace_answer(self, text: str) -> None:
        self._channels["answer"] = _BoundedChannel(self._limits["answer"], marker=self._truncation_marker("answer"))
        if not text and self._chat_answer is not None:
            self._chat_answer.markdown.set_plain_text("")
            self._rendered_answer_text = ""
        self._append_channel("answer", text, self.answer_view)

    def _append_channel(self, name: str, text: Any, view: QPlainTextEdit) -> None:
        channel = self._channels[name]
        visible = channel.append(text)
        if not visible:
            return
        if name == "answer":
            # Render directly into the chat MessageBubble without double-writing
            # into the permanently hidden answer_view QPlainTextEdit.
            self._paint_chat_answer(markdown=not self._active)
            return
        scroll_bar = view.verticalScrollBar()
        old_scroll_value = scroll_bar.value()
        follow_tail = old_scroll_value >= scroll_bar.maximum() - 1
        cursor = view.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(visible)
        view.setTextCursor(cursor)
        if follow_tail:
            view.ensureCursorVisible()
        else:
            scroll_bar.setValue(old_scroll_value)
        if channel.truncated:
            view.setToolTip(self._truncation_tooltip(name, channel.limit))
            if name == "sql":
                self.copy_sql_button.setEnabled(False)
                self.put_sql_button.setEnabled(False)
                warning = (
                    "SQL 显示已截断，复制/放入编辑器已停用，避免误称为完整查询。"
                    if self._display_language == "zh" else
                    "SQL display is truncated; copy and editor handoff are disabled so it is not presented as complete."
                )
                self.copy_sql_button.setToolTip(warning)
                self.put_sql_button.setToolTip(warning)

    def _reset_channels(self) -> None:
        self._turn_text = ""
        self._turn_prefix = ""
        self._rendered_answer_text = ""
        self._chat_answer = None
        self._tool_rows.clear()
        self._tool_timings.clear()
        self._tool_step_seq = 0
        self.details_button.setChecked(False)
        self._channels = {
            key: _BoundedChannel(limit, marker=self._truncation_marker(key))
            for key, limit in self._limits.items()
        }
        self._query_ids.clear()
        self._evidence_ids.clear()
        self._first_query_failure = None
        self._count_results.clear()
        self._seen_sql_keys.clear()
        for view in (
            self.reasoning_view,
            self.answer_view,
            self.evidence_view,
            self.sql_view,
            self.result_preview_view,
        ):
            view.clear()
            view.setToolTip("")
        self._refresh_query_label()
        self._set_result_status("尚无最终结果", "neutral", "No final result yet")
        self.copy_sql_button.setEnabled(True)
        self.put_sql_button.setEnabled(True)
        self.copy_sql_button.setToolTip(
            "复制已显示的完整 SQL" if self._display_language == "zh" else "Copy the complete displayed SQL"
        )
        self.put_sql_button.setToolTip(
            "将已显示的完整 SQL 放入手动编辑器" if self._display_language == "zh" else
            "Insert the complete displayed SQL into the manual editor"
        )

    def _set_phase(self, value: Any, english: Any | None = None) -> None:
        zh_text = _bounded_label(value, 160) or "—"
        en_text = _bounded_label(value if english is None else english, 160) or "—"
        self._phase_texts = (zh_text, en_text)
        self._apply_phase_copy()

    def _set_progress_value(self, value: Any) -> None:
        if value is None:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat(
                "等待模型提供进度" if self._display_language == "zh" else "Waiting for provider progress"
            )
            self.progress_bar.setProperty("hasProgress", False)
            self.progress_bar.hide()
            return
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        number = number * 100 if 0 <= number <= 1 else number
        number = max(0.0, min(100.0, number))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(int(number))
        self.progress_bar.setFormat(f"{int(number)}%")
        self.progress_bar.setProperty("hasProgress", True)
        self.progress_bar.show()

    def _progress_from_payload(self, payload: Mapping[str, Any]) -> None:
        raw = payload.get("progress", payload.get("percent"))
        if isinstance(raw, Mapping):
            current = raw.get("value", raw.get("current"))
            total = raw.get("total")
            try:
                raw = float(current) / float(total) * 100 if float(total) > 0 else None
            except (TypeError, ValueError, ZeroDivisionError):
                raw = None
        if raw is not None:
            self._set_progress_value(raw)

    def _refresh_query_label(self) -> None:
        if not self._query_ids:
            self.query_id_label.setText("query_id：—" if self._display_language == "zh" else "query_id: —")
            return
        joined = ", ".join(_bounded_label(item, 80) for item in self._query_ids)
        prefix = "query_id：" if self._display_language == "zh" else "query_id: "
        self.query_id_label.setText(_bounded_label(f"{prefix}{joined}", 240))
        self.query_id_label.setToolTip("\n".join(self._query_ids))

    def _set_result_status(self, text: str, role: str, english: str | None = None) -> None:
        self._result_status_texts = (
            _bounded_label(text, 220),
            _bounded_label(text if english is None else english, 220),
        )
        self._result_status_role = str(role or "neutral")
        self._apply_result_status_copy()
        if self._terminal_seen:
            if not self._channels["answer"].value and self._terminal_seen == "final" and not self._failure_reason:
                self._ensure_chat_answer().mark_complete(empty_answer_text("", self._display_language))
            elif self._chat_answer is not None or self._failure_reason:
                self._paint_chat_answer(markdown=True)
            self._sync_compact_rail()

    def _any_channel_truncated(self) -> bool:
        return any(channel.truncated for channel in self._channels.values())

    def _set_cancel_pending(self, value: bool) -> None:
        value = bool(value)
        changed = value != self._is_cancel_pending
        self._is_cancel_pending = value
        self._refresh_send_availability()
        if changed:
            self.cancel_pending_changed.emit(value)

    @pyqtSlot()
    def _refresh_send_availability(self) -> None:
        if not hasattr(self, "send_button"):
            return
        has_prompt = bool(self.prompt_input.toPlainText().strip())
        self.send_button.setEnabled(has_prompt and not self._active and not self._is_cancel_pending)

    @pyqtSlot()
    def _on_send_prompt(self) -> None:
        prompt = self.prompt_input.toPlainText().strip()
        if not prompt or self._active or self._is_cancel_pending:
            return
        self.prompt_send_requested.emit(prompt)

    @pyqtSlot()
    def _on_stop_clicked(self) -> None:
        if not self._active or self._is_cancel_pending or not self._run_id:
            return
        self._stop_was_requested = True
        self._set_cancel_pending(True)
        self.stop_button.setEnabled(False)
        self._set_phase("停止请求已发送，等待取消确认…", "Stop requested; waiting for cancellation confirmation…")
        self._set_result_status("取消待确认", "warning", "Cancellation pending")
        self.stop_requested.emit(self._run_id)
        self.cancel_requested.emit(self._run_id)
        self.cancel_pending.emit(self._run_id)

    @pyqtSlot()
    def _on_copy_sql(self) -> None:
        sql = self._channels["sql"].value.rstrip()
        self.copy_sql_requested.emit(sql)
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(sql)

    @pyqtSlot()
    def _on_put_sql(self) -> None:
        sql = self._channels["sql"].value.rstrip()
        self.put_sql_with_lineage_requested.emit(sql, self._channel_sql_lineage)
        self.put_sql_requested.emit(sql)
        self.manual_sql_requested.emit(sql)

    @pyqtSlot(str)
    def _on_chat_apply_sql(self, sql: str) -> None:
        text = format_sql_with_semicolons(str(sql or "").strip())
        if not text:
            return
        self.put_sql_with_lineage_requested.emit(text, self._channel_sql_lineage)
        self.put_sql_requested.emit(text)
        self.manual_sql_requested.emit(text)

    @pyqtSlot(str)
    def _on_chat_run_sql(self, sql: str) -> None:
        text = format_sql_with_semicolons(str(sql or "").strip())
        if not text:
            return
        self.run_sql_with_lineage_requested.emit(text, self._channel_sql_lineage)
        self.run_sql_requested.emit(text)

    @pyqtSlot(str, str)
    def _on_chat_bubble_apply_sql(self, message_id: str, sql: str) -> None:
        text = format_sql_with_semicolons(str(sql or "").strip())
        if not text:
            return
        lineage = self._bubble_lineages.get(str(message_id or ""))
        self.put_sql_with_lineage_requested.emit(text, lineage)
        self.put_sql_requested.emit(text)
        self.manual_sql_requested.emit(text)

    @pyqtSlot(str, str)
    def _on_chat_bubble_run_sql(self, message_id: str, sql: str) -> None:
        text = format_sql_with_semicolons(str(sql or "").strip())
        if not text:
            return
        lineage = self._bubble_lineages.get(str(message_id or ""))
        self.run_sql_with_lineage_requested.emit(text, lineage)
        self.run_sql_requested.emit(text)

    @pyqtSlot()
    def _on_new_conversation(self) -> None:
        self.reset_run()
        self.new_conversation_requested.emit()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._disposed = True
        self._binding_generation += 1
        self._active = False
        self._terminal_seen = None
        self._set_cancel_pending(False)
        bridge = getattr(self, "_event_bridge", None)
        if bridge is not None:
            try:
                bridge.received.disconnect(self._consume_queued_event)
            except (TypeError, RuntimeError):
                pass
        super().closeEvent(event)


# Short names keep the host import concise.
AgentPanel = DataCenterAgentPanel


__all__ = ["AgentEventFacade", "AgentPanel", "DataCenterAgentPanel"]
