# -*- coding: utf-8 -*-
"""Agent 工作台：独立面板，绑定项目目录后运行受控 ReAct 任务。

从 ModelChatPanel 的工作台模式完整提取（v3.0 导航重构），
不再依赖聊天上下文，作为"模型 → 工作"子菜单的独立页面。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import uuid
import weakref
from collections import deque

from PyQt6.QtCore import (
    QEvent, QObject, QPointF, QRect, QSize, Qt, QThread, QTimer, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QKeyEvent, QTextCursor, QTextOption
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton,
    QSizePolicy, QSplitter, QTabWidget, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from config import load_settings
from tools import harness_project
from tools.agent_store import (
    create_conversation,
    commit_conversation_result,
    delete_conversation,
    delete_workspace,
    empty_workspace,
    list_workspaces,
    load_index,
    load_workspace,
    rename_conversation,
    save_workspace,
    set_active_conversation,
    update_workspace,
)
from tools.agent_runtime import (
    IGNORED_DIR_NAMES,
    IMAGE_EXTENSIONS,
    MAX_VISION_ATTACHMENTS_PER_TURN,
    MAX_VISION_ATTACHMENT_BYTES,
    MAX_VISION_TOTAL_BYTES,
    MAX_VISION_WIRE_RAW_BYTES,
    WHITELIST_EXTENSIONS,
    has_valid_image_signature,
    resolve_vision_image_path,
)
from tools.intranet_llm import list_enabled_items
from tools.sql_guard import redact_error
from ui.agent_host import GLOBAL_WORKSPACE_GATE, LosslessEventQueue
from ui.chat_kit import (
    ChatView,
    ContextUsageSnapshot,
    ContextWindowPillButton,
    InlineApprovalCard,
    ToolStepLine,
    install_ime_enter_guard,
)
from ui.confirm_dialog import confirm_action, show_error, show_warning
from ui.data_center.agent_panel import empty_answer_text
from ui.design_system import apply_button
from ui.field_metrics import size_pick_combo
from ui.page_chrome import make_page_header
from ui.splitter_prefs import install_splitter_prefs


_CONTEXT_BUDGET_KEYS = {
    'schema', 'status', 'estimate_kind', 'input_estimate',
    'context_window_known', 'output_reserve', 'messages_kept',
    'messages_dropped', 'reason',
}
_CONTEXT_BUDGET_V3_OPTIONAL_KEYS = {
    'instructions_tokens', 'conversation_tokens', 'context_window_tokens',
    'calibrated', 'actual_prompt_tokens',
}
_CONTEXT_BUDGET_V2_KEYS = {
    'schema', 'status', 'estimate_kind', 'request_byte_limit',
}
_CONTEXT_BUDGET_MAX_REQUEST_BYTES = 10_000_000
_CONTEXT_BUDGET_REASONS = {
    'trimmed_to_known_input_budget',
    'trimmed_to_application_budget_window_unknown',
    'within_known_input_budget',
    'within_application_budget_window_unknown',
    'memory_compacted', 'memory_omitted', 'auto_compacted',
    'pending_exchange', 'invalid_input', 'private_reasoning_content',
    'incomplete_history', 'estimator_error', 'invalid_estimate',
    'context_anchors_too_large', 'estimator_inconsistent',
}
_CONFLICT_VIEWER_MAX_CHARS = 256 * 1024
_ARTIFACT_TOOLS = frozenset({'write_file', 'edit_file', 'multi_edit', 'create_ppt'})
# Strict safe extension allowlist for direct QDesktopServices.openUrl;
# anything outside this list (executables, scripts, SVG/HTA/CHM, etc.) reveals folder instead.
_SAFE_DIRECT_OPEN_EXTS = frozenset({
    '.txt', '.md', '.markdown', '.json', '.csv', '.tsv', '.yaml', '.yml',
    '.xml', '.log', '.sql', '.html', '.htm', '.pdf',
    '.doc', '.docx', '.xls', '.xlsx', '.xlsm', '.ppt', '.pptx',
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp',
})
_DESTRUCTIVE_CONFIRM_HINTS = ('删除', 'delete', 'remove', '清空', 'svn 提交', 'commit')


_ROLE_PREFIXES = ('👤', '🤖', '🔧')

_STEP_LABELS = {
    'list_dir': '列出目录',
    'find_files': '查找文件',
    'read_file': '读取',
    'read_image': '读取图片',
    'search_code': '搜索',
    'write_file': '写入',
    'edit_file': '修改',
    'multi_edit': '批量修改',
    'delete_file': '删除',
    'create_ppt': '生成 PPT',
    'run_test': '运行测试',
    'run_svn': 'SVN',
    'submit_plan': '提交计划',
}


def _strip_role_prefix(content) -> str:
    text = str(content or '').lstrip()
    while text[:1] and text[:1] in ''.join(_ROLE_PREFIXES):
        text = text[1:].lstrip()
    return text


def _tool_step_target(name, arguments) -> str:
    tool = str(name or '').strip()
    args = arguments if isinstance(arguments, dict) else {}
    if tool == 'list_dir':
        target = str(args.get('path') or '').strip() or '项目根目录'
        depth = args.get('max_depth')
        if depth and str(depth).isdigit() and int(depth) > 1:
            target += f'（深度 {depth}）'
    elif tool == 'find_files':
        pattern = str(args.get('pattern') or '').strip()
        scope = str(args.get('path') or '').strip()
        target = f'“{pattern}”' + (f'（{scope}）' if scope else '')
    elif tool == 'search_code':
        pattern = str(args.get('pattern') or '').strip()
        scope = str(args.get('file_pattern') or '').strip()
        target = f'“{pattern}”' + (f'（{scope}）' if scope else '')
    elif tool == 'run_test':
        target = str(args.get('args') or '').strip()
    elif tool == 'run_svn':
        target = str(args.get('operation') or '').strip()
    elif tool == 'create_ppt':
        path_txt = str(args.get('path') or '').strip()
        title_txt = str(args.get('title') or '').strip()
        target = f'{path_txt}（{title_txt}）' if title_txt else path_txt
    else:
        target = str(args.get('path') or '').strip()
        if tool == 'read_file':
            start_line = args.get('start_line')
            end_line = args.get('end_line')
            if start_line is not None or end_line is not None:
                s = start_line or 1
                target += f'（第 {s}–{end_line} 行）' if end_line else f'（从第 {s} 行起）'
            elif args.get('start_offset'):
                target += f'（从第 {args.get("start_offset")} 个字符起）'
    return target


class _StepGroup(QFrame):
    """一轮任务的执行过程：工具步骤 + 模型中间说明，默认折叠成一行摘要。"""

    def __init__(self, *, live: bool = False, language: str = 'zh', parent=None, skill_title: str = ''):
        super().__init__(parent)
        self.setObjectName('agent-steps-card')
        self._live = live
        self._zh = language == 'zh'
        self._skill_title = skill_title
        self._steps = 0
        self._live_steps: dict[str, ToolStepLine] = {}
        self._notes = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.toggle = QToolButton(self)
        self.toggle.setObjectName('agent-steps-toggle')
        self.toggle.setCheckable(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.toggled.connect(self._set_expanded)
        layout.addWidget(self.toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.body = QWidget(self)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(10, 0, 0, 0)
        self.body_layout.setSpacing(4)
        layout.addWidget(self.body)
        self.toggle.setChecked(live)
        self._set_expanded(live)

    def add_step(self, name, arguments, state, *, call_id: str = '') -> None:
        # A repeated ID in this task replays the cached result, not another operation.
        if call_id and call_id in self._live_steps:
            return
        label = _STEP_LABELS.get(str(name or ''), '')
        if name == 'search_code' and isinstance(arguments, dict):
            if arguments.get('mode') == 'definitions':
                label = '查找定义' if self._zh else 'Find definitions'
            elif arguments.get('mode') == 'references':
                label = '查找引用候选' if self._zh else 'Find possible references'
        row = ToolStepLine(name, _tool_step_target(name, arguments), state, seconds=None, label=label)
        self.body_layout.addWidget(row)
        if self._live:
            self._live_steps[call_id or uuid.uuid4().hex] = row
        self._steps += 1
        self._refresh_title()

    def resolve_step(self, call_id: str, ok: bool) -> None:
        row = self._live_steps.get(call_id)
        if row is not None and row.property('state') == 'running':
            row.set_state('ok' if ok else 'failed')

    def add_note(self, text: str) -> None:
        """模型在调用工具前说的话：只保留一行，悬停看全文。"""
        full = ' '.join(str(text or '').split())
        if not full:
            return
        note = QLabel(full if len(full) <= 90 else full[:88] + '…')
        note.setObjectName('agent-step-note')
        note.setToolTip(full[:2000])
        note.setWordWrap(True)
        self.body_layout.addWidget(note)
        self._notes += 1
        self._refresh_title()

    def finish(self) -> None:
        # Interrupted calls may have no receipt. Never leave a spinner or infer success.
        for row in self._live_steps.values():
            if row.property('state') == 'running':
                row.set_state('recorded')
        self._live_steps.clear()
        self._live = False
        self.toggle.setChecked(False)
        self._refresh_title()

    def step_count(self) -> int:
        return self._steps

    def _set_expanded(self, expanded: bool) -> None:
        self.body.setVisible(bool(expanded))
        self._refresh_title()

    def _refresh_title(self) -> None:
        self.toggle.setArrowType(
            Qt.ArrowType.DownArrow if self.toggle.isChecked() else Qt.ArrowType.RightArrow
        )
        if self._live:
            text = f'正在执行 · 已 {self._steps} 步' if self._zh else f'Working · {self._steps} steps'
        else:
            text = f'执行了 {self._steps} 步' if self._zh else f'{self._steps} steps'
        if self._skill_title:
            skill = f'使用技能 · {self._skill_title}' if self._zh else f'Skill · {self._skill_title}'
            text = f'{text} · {skill}' if self._steps else skill
        self.toggle.setText(text)


class _WorkbenchBridge(QObject):
    """把 worker 请求交给 GUI 线程；统一基于 ApprovalFuture + 非阻塞内联审批卡片，进度无损队列分发。"""

    confirmRequested = pyqtSignal(object)
    dismissRequested = pyqtSignal(str, str)

    def __init__(self, owner: 'AgentWorkbenchPanel'):
        super().__init__(owner)
        self._owner = owner
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self._active_cards: dict[str, InlineApprovalCard] = {}
        self._progress_queue = LosslessEventQueue(max_delta_chars=512 * 1024)
        self.confirmRequested.connect(self._show_confirmation, Qt.ConnectionType.QueuedConnection)
        self.dismissRequested.connect(self._on_dismiss_requested, Qt.ConnectionType.QueuedConnection)

    def confirm(self, task_id: str, title: str, content: str, cancellation) -> bool:
        accepted, _ = self._request_confirmation(task_id, title, content, cancellation)
        return accepted

    def confirm_file(self, task_id: str, title: str, content: str, cancellation) -> tuple[bool, bool]:
        return self._request_confirmation(task_id, title, content, cancellation, file_scope=True)

    def request_approval(self, task_id: str, request, *, cancellation):
        """Unified ApprovalPolicy entry backed directly by ApprovalFuture + active deadline token."""
        from tools.agent_core import ApprovalDecision, ApprovalFuture

        if self._owner._closing or cancellation.is_cancelled():
            return ApprovalDecision.cancel(cancellation.reason or 'cancelled')
        future = ApprovalFuture(request)
        request_id = str(request.request_id or uuid.uuid4().hex)
        entry = {
            'id': request_id,
            'task_id': task_id,
            'title': str(request.title or ''),
            'content': str(request.summary or ''),
            'cancellation': cancellation,
            'future': future,
            'file_scope': bool(request.allow_grant_target),
        }
        with self._lock:
            if self._owner._closing or cancellation.is_cancelled():
                return ApprovalDecision.cancel(cancellation.reason or 'cancelled')
            self._pending[request_id] = entry
        self.confirmRequested.emit(entry)
        decision = future.wait(cancellation=cancellation)
        with self._lock:
            self._pending.pop(request_id, None)
        if decision.cancelled or cancellation.is_cancelled() or self._owner._closing:
            zh = self._owner.language == 'zh'
            reason_label = (
                ('已超时' if zh else 'Timed out')
                if 'timeout' in str(decision.note or cancellation.reason or '').lower()
                else ('已取消' if zh else 'Cancelled')
            )
            try:
                self.dismissRequested.emit(request_id, reason_label)
            except RuntimeError:
                pass
            return ApprovalDecision.cancel(decision.note or cancellation.reason or 'cancelled')
        return decision

    def _request_confirmation(self, task_id, title, content, cancellation, *, file_scope=False):
        from tools.agent_core import ApprovalRequest, RiskLevel

        req = ApprovalRequest(
            request_id=uuid.uuid4().hex,
            run_id=str(task_id or ''),
            kind='file_change' if file_scope else 'action',
            title=str(title or ''),
            summary=str(content or ''),
            risk_level=RiskLevel.WRITE,
            allow_grant_target=bool(file_scope),
        )
        decision = self.request_approval(task_id, req, cancellation=cancellation)
        accepted = bool(decision.approved and not cancellation.is_cancelled())
        return accepted, bool(accepted and decision.grant_target)

    @pyqtSlot(str, str)
    def _on_dismiss_requested(self, request_id: str, reason: str):
        self._dismiss_card(request_id, reason)

    @pyqtSlot(object)
    def _show_confirmation(self, request: dict):
        request_id = str(request.get('id') or '')
        future = request.get('future')
        if not self._owner._task_is_current(request.get('task_id')):
            self.resolve(request_id, False)
            return
        if ((future is not None and future.done) or request['cancellation'].is_cancelled()
                or self._owner._closing):
            self.resolve(request_id, False)
            return
        zh = self._owner.language == 'zh'
        title_text = str(request.get('title') or self._owner._title())
        title_low = title_text.casefold()
        is_destructive = any(hint in title_low for hint in _DESTRUCTIVE_CONFIRM_HINTS)
        scope_text = (
            ('本次任务允许继续写入此文件' if zh else 'Allow this file for this task')
            if request['file_scope'] else ''
        )
        confirm_label = (
            ('确认删除' if zh else 'Confirm delete')
            if ('删除' in title_low or 'delete' in title_low)
            else ('确认并应用' if zh else 'Confirm and apply')
        )
        card = InlineApprovalCard(
            request_id=request_id,
            title=title_text,
            content=str(request.get('content') or ''),
            confirm_text=confirm_label,
            danger=is_destructive,
            file_scope=bool(request['file_scope']),
            scope_text=scope_text,
            language=self._owner.language,
        )
        self._active_cards[request_id] = card

        def on_decided(accepted: bool, allow_continued: bool, rid: str = request_id, req: dict = request):
            self._active_cards.pop(rid, None)
            still_valid = bool(
                accepted
                and not req['cancellation'].is_cancelled()
                and self._owner._task_is_current(req.get('task_id'))
            )
            self.resolve(rid, still_valid, bool(req['file_scope'] and allow_continued))

        card.decided.connect(on_decided)
        self._owner._insert_thread_widget(card)
        self._owner._set_transient_status(
            '等待您在对话区确认操作…' if zh else 'Waiting for your inline approval…'
        )

    def _dismiss_card(self, request_id: str, reason: str = ''):
        card = self._active_cards.pop(request_id, None)
        if card is None:
            return
        try:
            card.resolve_external(reason)
        except RuntimeError:
            pass

    def resolve(self, request_id: str, accepted: bool, allow_continued: bool = False):
        if not request_id:
            return
        from tools.agent_core import ApprovalDecision

        with self._lock:
            request = self._pending.pop(request_id, None)
            if request is None:
                return
            future = request.get('future')
        if future is not None:
            if accepted:
                decision = (
                    ApprovalDecision.approve_for_target()
                    if allow_continued
                    else ApprovalDecision.approve_once()
                )
            else:
                decision = ApprovalDecision.deny()
            future.resolve(decision)

    def cancel_task(self, task_id: str):
        with self._lock:
            entries = [
                (rid, req.get('future'))
                for rid, req in list(self._pending.items())
                if req.get('task_id') == task_id
            ]
            for rid, _fut in entries:
                self._pending.pop(rid, None)
        reason = '已取消' if self._owner.language == 'zh' else 'Cancelled'
        for rid, future in entries:
            self._dismiss_card(rid, reason)
            if future is not None:
                future.cancel('cancelled')

    def cancel_all(self):
        with self._lock:
            entries = [(rid, req.get('future')) for rid, req in self._pending.items()]
            self._pending.clear()
        reason = '已取消' if self._owner.language == 'zh' else 'Cancelled'
        for rid in list(self._active_cards):
            self._dismiss_card(rid, reason)
        for _rid, future in entries:
            if future is not None:
                future.cancel('cancelled')

    def progress(self, task_id: str, kind: str, content: str):
        self._progress_queue.push(task_id, kind, content)

    def take_progress(self):
        return self._progress_queue.drain()


class _BridgeApprovalPolicy:
    """Adapter binding ``_WorkbenchBridge`` to one task as a standard ``ApprovalPolicy``."""

    def __init__(self, bridge: _WorkbenchBridge, task_id: str) -> None:
        self._bridge = bridge
        self._task_id = task_id

    def request_approval(self, request, *, cancellation):
        return self._bridge.request_approval(self._task_id, request, cancellation=cancellation)


class _RollbackWorker(QThread):
    """Run ShadowCheckpointManager.rollback_run off the GUI thread under workspace gate."""

    completed = pyqtSignal(str, str, object)  # run_id, ws_dir, RollbackReport

    def __init__(self, run_id: str, ws_dir: str, checkpoint, owner_id: str, *, remove_created: bool = True):
        super().__init__()
        self.run_id = run_id
        self.ws_dir = ws_dir
        self.checkpoint = checkpoint
        self.owner_id = owner_id
        self.remove_created = bool(remove_created)

    def run(self):
        from tools.workbench.checkpoint import RollbackReport

        try:
            report = self.checkpoint.rollback_run(self.ws_dir, remove_created=self.remove_created)
        except Exception as exc:
            report = RollbackReport(ok=False, run_id=self.run_id, errors=(type(exc).__name__,))
        self.completed.emit(self.run_id, self.ws_dir, report)


class _WorkbenchWorker(QThread):
    completed = pyqtSignal(str, str, list, list)  # task_id, final_answer, messages, tool_calls
    failed = pyqtSignal(str, str)                 # task_id, error

    def __init__(self, user_message, workspace_dir, model_cfg,
                 messages, tool_calls, plan_confirm, confirm_cb, progress_cb,
                 *, task_id, workspace_id, conversation_id, cancellation,
                 model_adapter=None, memory_binding=None, context_memory=None,
                 image_attachments=None, image_data_urls=None, confirm_file_cb=None, skill_snapshot=None,
                 raw_user_prompt=None, checkpoint=None, approval_policy=None):
        super().__init__()
        self.task_id = task_id
        self.workspace_id = workspace_id
        self.conversation_id = conversation_id
        self.user_message = user_message
        self.raw_user_prompt = raw_user_prompt
        self.workspace_dir = workspace_dir
        self.model_cfg = model_cfg
        self.messages = messages
        self.tool_calls = tool_calls
        self.plan_confirm = plan_confirm
        self.confirm_cb = confirm_cb
        self.confirm_file_cb = confirm_file_cb
        self.approval_policy = approval_policy
        self.progress_cb = progress_cb
        self.cancellation = cancellation
        self.model_adapter = model_adapter
        self.memory_binding = memory_binding
        self.context_memory = context_memory
        self.image_attachments = list(image_attachments or [])
        self.image_data_urls = list(image_data_urls or [])
        self.skill_snapshot = skill_snapshot
        self.checkpoint = checkpoint
        self.failure_reason = ''
        self.perf_stats: dict | None = None

    def _capture_terminal_event(self, event):
        if event.event_type in {'final', 'failed', 'cancelled', 'budget_exhausted'}:
            reason = str(event.payload.get('failure_reason') or '')
            if reason:
                self.failure_reason = reason
            raw_perf = event.payload.get('perf_stats')
            if isinstance(raw_perf, dict):
                from tools.agent_core.token_estimator import normalize_perf_stats
                clean_perf = normalize_perf_stats(raw_perf)
                if clean_perf is not None:
                    self.perf_stats = clean_perf

    def stop(self):
        self.cancellation.cancel('cancelled')

    def run(self):
        from tools.agent_runtime import run_agent_loop
        try:
            import inspect
            params = inspect.signature(run_agent_loop).parameters
            kwargs = dict(
                user_message=self.user_message,
                workspace_dir=self.workspace_dir,
                model_cfg=self.model_cfg,
                messages=self.messages,
                tool_calls=self.tool_calls,
                plan_confirm=self.plan_confirm,
                confirm_cb=self.confirm_cb,
                progress_cb=lambda kind, content: self.progress_cb(self.task_id, kind, content),
            )
            if 'cancellation' in params:
                kwargs['cancellation'] = self.cancellation
            else:
                kwargs['cancel_cb'] = self.cancellation.is_cancelled
            if 'event_cb' in params:
                kwargs['event_cb'] = self._capture_terminal_event
            if self.confirm_file_cb is not None and 'confirm_file_cb' in params:
                kwargs['confirm_file_cb'] = self.confirm_file_cb
            if self.model_adapter is not None and 'model_adapter' in params:
                kwargs['model_adapter'] = self.model_adapter
            if self.memory_binding is not None and 'memory_binding' in params:
                kwargs['memory_binding'] = self.memory_binding
                kwargs['context_memory'] = self.context_memory
                kwargs['memory_cb'] = lambda value: setattr(self, 'context_memory', value)
            if self.image_attachments and 'image_attachments' in params:
                kwargs['image_attachments'] = list(self.image_attachments)
            if self.image_data_urls and 'image_data_urls' in params:
                kwargs['image_data_urls'] = list(self.image_data_urls)
            if self.skill_snapshot is not None:
                kwargs['skill_snapshot'] = self.skill_snapshot
            if self.raw_user_prompt is not None and 'raw_user_prompt' in params:
                kwargs['raw_user_prompt'] = self.raw_user_prompt
            if self.checkpoint is not None and 'checkpoint' in params:
                kwargs['checkpoint'] = self.checkpoint
            if self.approval_policy is not None and 'approval_policy' in params:
                kwargs['approval_policy'] = self.approval_policy
            from tools.agent_diag import log_agent_event
            log_agent_event('wb_run_start', task=self.task_id)
            final, msgs, tcs = run_agent_loop(**kwargs)
            log_agent_event('wb_run_end', task=self.task_id, answer_chars=len(str(final or '')), tools=len(tcs or []))
            self.completed.emit(self.task_id, final, msgs, tcs)
        except Exception as exc:
            # 关键：子线程任何异常都必须阻止进程崩溃，转发到主线程显示
            import traceback
            detail = redact_error(str(exc)) or exc.__class__.__name__
            trace = traceback.format_exc()
            self.failed.emit(self.task_id, f'{detail}\n{trace[-1200:]}')


class _AgentPingWorker(QThread):
    completed = pyqtSignal(object)

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = dict(cfg)

    def run(self):
        from tools.intranet_llm import ping_model
        self.completed.emit(ping_model(self.cfg))


class _PasteWorker(QThread):
    """Store clipboard images without accessing the clipboard or widgets from this thread."""

    def __init__(self, images):
        super().__init__()
        self.images = images
        self.saved = []

    def run(self):
        import config
        from ui.chat_kit.attachments import save_pasted_image

        paste_dir = os.path.join(config.AGENT_DIR, 'pasted_images')
        for image in self.images:
            if self.isInterruptionRequested():
                return
            try:
                self.saved.append(save_pasted_image(
                    image, paste_dir, max_bytes=MAX_VISION_ATTACHMENT_BYTES,
                    cancel_cb=self.isInterruptionRequested,
                ))
            except Exception as exc:
                self.saved.append({'ok': False, 'error': type(exc).__name__})


class _VisionWorker(QThread):
    """Encode a whole turn off the UI thread, before creating a run or persisting messages."""

    def __init__(self, paths: list[str], text_bytes: int):
        super().__init__()
        self.paths = paths
        self.text_bytes = text_bytes
        self.urls = []

    def run(self):
        from ui.chat_kit.attachments import prepare_vision_data_uris
        try:
            prepared = prepare_vision_data_uris(
                self.paths, max_total_raw_bytes=MAX_VISION_WIRE_RAW_BYTES,
                payload_text_bytes=self.text_bytes, cancel_cb=self.isInterruptionRequested,
            )
            if not self.isInterruptionRequested() and len(prepared) == len(self.paths):
                self.urls = [item['data_uri'] for item in prepared]
        except Exception as exc:
            from tools.agent_diag import log_agent_event
            log_agent_event('wb_image_prepare_failed', error_type=type(exc).__name__)


class _CheckpointWorker(QThread):
    """Read history sequentially. Only the panel owns the target widgets."""

    loaded = pyqtSignal(int, str, object, object, object)
    interrupted_run = pyqtSignal(int, str, object, object)

    def __init__(self, generation, ws_dir, runs, scan_interrupted, cache, origins):
        super().__init__()
        self.generation = generation
        self.ws_dir = ws_dir
        self.runs = runs
        self.scan_interrupted = scan_interrupted
        self.origins = origins
        self.cache = cache

    def run(self):
        from tools.agent_diag import log_agent_event
        from tools.workbench.checkpoint import ShadowCheckpointManager
        from tools.workbench.workspace_changes import load_run_diff_stats
        from tools.workbench.sandbox import validate_path

        pending = []
        if self.scan_interrupted and not self.isInterruptionRequested():
            try:
                for info in ShadowCheckpointManager.list_workspace_runs(self.ws_dir):
                    rid = info['run_id']
                    if rid in self.runs:
                        continue
                    origin = info.get('workbench_origin')
                    if origin in self.origins or (origin is None and info.get('has_pending')):
                        pending.append(rid)
            except Exception as exc:
                log_agent_event('wb_checkpoint_list_failed', error_type=type(exc).__name__)
        for rid in [*pending, *reversed(self.runs)]:
            if self.isInterruptionRequested():
                return
            try:
                cp = ShadowCheckpointManager.open_existing(rid, self.ws_dir)
                if not cp or cp.run_id != rid:
                    continue
                valid = cp.has_valid_backup(expected_workspace_dir=self.ws_dir)
                if cp.workbench_origin is not None and cp.workbench_origin not in self.origins:
                    continue
                # Accessors acquire the checkpoint directory lock. Keep them off the GUI thread too.
                files = cp.touched_files
                if not files or self.isInterruptionRequested():
                    continue
                if rid not in self.runs:
                    # Older runs have no conversation binding. Only surface their original
                    # pending-write warning, never guess ownership of completed edits.
                    uncertain = set(cp.pending_files)
                    if cp.workbench_origin is not None or (uncertain and valid):
                        paths = {}
                        for rel in files:
                            if self.isInterruptionRequested():
                                return
                            ok, resolved, _ = validate_path(rel, self.ws_dir)
                            if not ok:
                                break
                            paths[rel] = os.path.isfile(resolved)
                        else:
                            self.interrupted_run.emit(self.generation, rid, cp, (paths, uncertain, valid))
                    continue
                if not valid:
                    continue
                stats = load_run_diff_stats(
                    self.ws_dir, rid, cache=self.cache, cancel_cb=self.isInterruptionRequested,
                ) if self.runs[rid] else {}
                self.loaded.emit(self.generation, rid, cp, files, stats)
            except Exception as exc:
                log_agent_event('wb_checkpoint_read_failed', error_type=type(exc).__name__)


class _WorkspaceChangesWorker(QThread):
    """Scan workspace Agent checkpoints + Git/SVN file diffs off the GUI thread."""

    completed = pyqtSignal(int, str, object)  # (generation, workspace_dir, WorkspaceChangeSummary)

    def __init__(self, generation: int, workspace_dir: str, parent=None, *, limit=80, select_rel=''):
        super().__init__(parent)
        self._gen = int(generation)
        self._limit = limit
        self._select_rel = select_rel
        self._workspace_dir = str(workspace_dir or '')

    def run(self):
        from tools.workbench.workspace_changes import WorkspaceChangeSummary, collect_workspace_changes
        try:
            summary = collect_workspace_changes(
                self._workspace_dir, max_files=self._limit, select_rel=self._select_rel,
                cancel_cb=self.isInterruptionRequested,
            )
        except Exception as exc:
            summary = WorkspaceChangeSummary(workspace_dir=self._workspace_dir, error=str(exc))
        self.completed.emit(self._gen, self._workspace_dir, summary)


class AgentWorkbenchPanel(QWidget):
    open_model_settings = pyqtSignal(str)

    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        self._workspace_session = None   # 当前 workspace dict
        self._tool_calls = []            # 当前任务累计 tool_calls
        self._agent_worker = None        # _WorkbenchWorker 引用
        self._stale_workers: list[_WorkbenchWorker] = []
        self._ping_worker: _AgentPingWorker | None = None
        self._stale_ping_workers: list[_AgentPingWorker] = []
        self._rollback_workers: list[_RollbackWorker] = []
        self._rollback_bubbles: dict[str, object] = {}
        self._active_task = None
        self._closing = False
        self._close_pending = False
        self._shutdown_complete = False
        self._progress_timer = None
        self._stream_holder = None
        self._stream_body_text = ''
        self._failure_messages = {}
        self._run_checkpoints: dict[str, tuple[str, object]] = {}
        self._plan_confirm = False       # 默认直接执行；可在工具栏切换至「先列计划」两阶段模式
        self._pending_saves = {}
        self._save_error_persistent = False
        self._bridge = None              # 跨线程桥（延迟创建）
        self._send_hint_resize_pending = False
        self._file_attachments: list[str] = []
        self._image_attachments: list[str] = []
        self._vision_worker: _VisionWorker | _PasteWorker | None = None
        self._pending_vision = None
        self._transient_holder = None
        self._transient_indicator = None
        self._live_perf_stats = None
        self._live_perf_in_tool = False
        self._context_budget_state = None
        self._conflict_count = 0
        self._conflict_viewer = None
        self._history_gen = 0
        self._history_worker: _CheckpointWorker | None = None
        self._history_targets = {}
        self._history_pending = {}
        self._scan_interrupted = False
        self._line_count_cache = {}
        self._changes_scan_gen = 0
        self._changes_limit = 80
        self._changes_worker = None
        self._stale_changes_workers: list[QThread] = []
        self._pending_diff_select_rel = ''
        self._text_drafts = {}
        self._setup_ui()
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(40)
        self._progress_timer.timeout.connect(self._flush_progress)
        self._progress_timer.start()
        self.set_language(language)
        self._reload_models()
        # A damaged index must not be presented as a new empty workspace.
        try:
            metas = load_index(strict=True)
        except OSError:
            self.setEnabled(False)
            QTimer.singleShot(0, lambda: show_warning(
                self, self._title(), '工作区索引读取失败，已暂停编辑。请检查索引并重新打开工作台。'
                if self.language == 'zh' else 'Workspace index unavailable. Check it and reopen the workbench.',
            ))
            return
        if metas:
            self._select_workspace(str(metas[0].get('id') or ''), select_last_conv=True)
        else:
            self._refresh_space_tree()

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        toolbar = QWidget()
        top = QHBoxLayout(toolbar)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        header, self.page_title, self.page_subtitle = make_page_header(
            'Agent 工作台',
            '绑定项目目录，运行受控任务（只读写工作文件夹内文件）',
            'workbench',
        )
        # 模块 Tab 已显示“Agent 工作台”，页内只保留一行工具条
        header.hide()
        root.addWidget(header)
        self.model_combo = QComboBox(self)
        self.model_combo.hide()
        size_pick_combo(self.model_combo)
        # 窄窗口时模型名可收缩（悬停看全名），把宽度让给执行方式
        self.model_combo.setMinimumWidth(140)
        self.model_combo.setMaximumWidth(280)
        self.model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model_combo.setMinimumContentsLength(10)
        self.model_combo.setToolTip('任务执行使用的内网模型')
        self.dir_btn = QPushButton(self)
        apply_button(self.dir_btn, 'ghost', compact=True)
        self.dir_btn.clicked.connect(self._bind_directory)
        self.dir_btn.hide()

        self.model_combo.currentIndexChanged.connect(self._on_model_changed)

        self.exec_mode_combo = QComboBox(self)
        self.exec_mode_combo.hide()
        from ui.field_metrics import size_enum_combo
        size_enum_combo(self.exec_mode_combo, min_w=100, max_w=160)
        self.exec_mode_combo.currentIndexChanged.connect(self._on_exec_mode_changed)

        # 顶部细标题条：侧栏折叠开关 + 当前对话标题；模型与执行方式在输入框底栏（大模型桌面端习惯）
        self.sidebar_toggle_btn = QToolButton(self)
        self.sidebar_toggle_btn.setObjectName('agent-sidebar-toggle')
        self.sidebar_toggle_btn.setText('◧')
        self.sidebar_toggle_btn.setFixedSize(28, 28)
        self.sidebar_toggle_btn.setCheckable(True)
        self.sidebar_toggle_btn.setChecked(True)
        self.sidebar_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sidebar_toggle_btn.setToolTip('收起 / 展开工作区侧栏')
        self.sidebar_toggle_btn.clicked.connect(self._toggle_sidebar)
        top.addWidget(self.sidebar_toggle_btn, 0)

        self.thread_title = QLabel()
        self.thread_title.setObjectName('agent-thread-title')
        self.thread_title.setMinimumWidth(0)
        top.addWidget(self.thread_title, 1)

        self.header_dir_btn = QPushButton()
        apply_button(self.header_dir_btn, 'ghost', compact=True)
        self.header_dir_btn.setObjectName('agent-header-dir-btn')
        self.header_dir_btn.setMinimumWidth(88)
        self.header_dir_btn.setMaximumWidth(280)
        self.header_dir_btn.setIconSize(QSize(15, 15))
        self.header_dir_btn.clicked.connect(self._bind_directory)
        top.addWidget(self.header_dir_btn)

        self.diagnostics_btn = QPushButton('内网排障')
        apply_button(self.diagnostics_btn, 'secondary', compact=True)
        self.diagnostics_btn.setToolTip('只读排障：选择场景、日志材料与代码根，外发前必须确认')
        self.diagnostics_btn.clicked.connect(self._open_intranet_diagnostics)
        top.addWidget(self.diagnostics_btn)

        self.changes_toggle_btn = QPushButton()
        self.changes_toggle_btn.setObjectName('agent-changes-toggle-btn')
        self.changes_toggle_btn.setProperty('hasChanges', False)
        self.changes_toggle_btn.setCheckable(True)
        self.changes_toggle_btn.setChecked(False)
        self.changes_toggle_btn.setFixedHeight(28)
        self.changes_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.changes_toggle_btn.clicked.connect(self._toggle_changes_panel)
        top.addWidget(self.changes_toggle_btn)

        self.context_toggle_btn = QPushButton()
        apply_button(self.context_toggle_btn, 'ghost', compact=True)
        self.context_toggle_btn.setCheckable(True)
        # 项目文件面板默认收起，需要时再打开
        self.context_toggle_btn.setChecked(False)
        self.context_toggle_btn.clicked.connect(self._toggle_context_panel)
        top.addWidget(self.context_toggle_btn)

        self.conflicts_btn = QPushButton()
        apply_button(self.conflicts_btn, 'ghost', compact=True)
        self.conflicts_btn.setObjectName('agent-conflicts-btn')
        self.conflicts_btn.clicked.connect(self._open_conflict_viewer)
        self.conflicts_btn.hide()
        top.addWidget(self.conflicts_btn)
        self.retry_save_btn = QPushButton()
        apply_button(self.retry_save_btn, 'secondary', compact=True)
        self.retry_save_btn.clicked.connect(self._retry_unsaved_result)
        self.retry_save_btn.hide()
        top.addWidget(self.retry_save_btn)

        self.new_btn = QPushButton()
        self.new_btn.setObjectName('agent-new-ws-ghost')
        self.new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_btn.setFixedHeight(24)
        self.new_btn.clicked.connect(self._new_workspace)

        root.addWidget(toolbar)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setObjectName('agent-workbench-splitter')
        split.setChildrenCollapsible(False)
        split.setHandleWidth(16)
        split.setProperty('prismGutter', True)

        # 左栏：DeepSeek / 现代本地工作台风格（主动作 → 搜索 → 工作区树 → 底部目录卡片）
        left_card = QFrame()
        left_card.setObjectName('agent-space-card')
        self.space_card = left_card
        left_l = QVBoxLayout(left_card)
        left_l.setContentsMargins(10, 10, 10, 10)
        left_l.setSpacing(8)

        # 顶部「＋ 新对话」：在当前工作区新开对话（无工作区时先建工作区）
        self.new_ws_btn = QPushButton()
        apply_button(self.new_ws_btn, 'secondary', compact=False)
        self.new_ws_btn.setObjectName('agent-new-chat-btn')
        self.new_ws_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_ws_btn.setFixedHeight(34)
        self.new_ws_btn.setMinimumWidth(0)
        self.new_ws_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.new_ws_btn.clicked.connect(self._new_conversation)
        self.space_new_btn = self.new_ws_btn
        left_l.addWidget(self.new_ws_btn)

        self.space_search = QLineEdit()
        self.space_search.setObjectName('agent-space-search')
        self.space_search.setClearButtonEnabled(True)
        self.space_search.setFixedHeight(30)
        self.space_search.setMinimumWidth(0)
        self.space_search.textChanged.connect(self._filter_space_tree)
        left_l.addWidget(self.space_search)

        left_head = QHBoxLayout()
        left_head.setContentsMargins(4, 2, 2, 0)
        left_head.setSpacing(4)
        self.space_title = QLabel()
        self.space_title.setObjectName('agent-space-section-title')
        self.space_title.setMinimumWidth(0)
        self.space_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        left_head.addWidget(self.space_title, 1)
        left_head.addWidget(self.new_btn, 0)
        left_l.addLayout(left_head)

        self.space_tree = QTreeWidget()
        self.space_tree.setObjectName('agent-space-tree')
        self.space_tree.setHeaderHidden(True)
        self.space_tree.setIndentation(14)
        self.space_tree.setIconSize(QSize(16, 16))
        self.space_tree.setUniformRowHeights(True)
        self.space_tree.setAnimated(True)
        self.space_tree.setRootIsDecorated(True)
        self.space_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.space_tree.customContextMenuRequested.connect(self._on_space_tree_menu)
        self.space_tree.itemClicked.connect(self._on_space_clicked)
        left_l.addWidget(self.space_tree, 1)
        self.space_empty = QLabel()
        self.space_empty.setObjectName('field-hint')
        self.space_empty.setWordWrap(True)
        self.space_empty.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.space_empty.hide()
        left_l.addWidget(self.space_empty, 1)

        # 底部工作区目录卡片：图标 + 文件夹名 + 打开/更换按钮 + 单行省略完整路径
        self.workspace_dir_card = QFrame(left_card)
        self.workspace_dir_card.setObjectName('agent-workspace-card')
        self.workspace_dir_card.setProperty('bound', False)
        dir_card_l = QVBoxLayout(self.workspace_dir_card)
        dir_card_l.setContentsMargins(10, 8, 8, 8)
        dir_card_l.setSpacing(4)

        dir_top = QHBoxLayout()
        dir_top.setContentsMargins(0, 0, 0, 0)
        dir_top.setSpacing(6)

        self.dir_icon_label = QLabel(self.workspace_dir_card)
        self.dir_icon_label.setFixedSize(16, 16)
        self.dir_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dir_top.addWidget(self.dir_icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.dir_name_label = QLabel(self.workspace_dir_card)
        self.dir_name_label.setObjectName('agent-workspace-dir-name')
        self.dir_name_label.setMinimumWidth(0)
        self.dir_name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        dir_top.addWidget(self.dir_name_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.open_dir_btn = QToolButton(self.workspace_dir_card)
        self.open_dir_btn.setObjectName('agent-open-dir-btn')
        self.open_dir_btn.setFixedSize(24, 24)
        self.open_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_dir_btn.setToolTip('在资源管理器中打开目录')
        from ui.icons import qicon as _ui_qicon
        self.open_dir_btn.setIcon(_ui_qicon('external-open', size=13))
        self.open_dir_btn.setIconSize(QSize(13, 13))
        self.open_dir_btn.clicked.connect(self._open_bound_directory)
        self.open_dir_btn.hide()
        dir_top.addWidget(self.open_dir_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.bind_dir_btn = QPushButton(self.workspace_dir_card)
        self.bind_dir_btn.setObjectName('agent-bind-dir-btn')
        self.bind_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bind_dir_btn.setFixedHeight(24)
        self.bind_dir_btn.clicked.connect(self._bind_directory)
        dir_top.addWidget(self.bind_dir_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        dir_card_l.addLayout(dir_top)

        self.dir_label = QLabel(self.workspace_dir_card)
        self.dir_label.setObjectName('agent-workspace-dir-path')
        self.dir_label.setMinimumWidth(0)
        self.dir_label.setWordWrap(False)
        self.dir_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.dir_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dir_card_l.addWidget(self.dir_label)

        left_l.addWidget(self.workspace_dir_card, 0)
        split.addWidget(left_card)

        # 中栏：消息流 + 自适应高度输入框
        center_host = QWidget()
        center_l = QVBoxLayout(center_host)
        center_l.setContentsMargins(0, 0, 0, 0)
        center_l.setSpacing(10)
        self.center_split = None

        thread_container = QFrame()
        thread_container.setObjectName('agent-thread-card')
        self.thread_card = thread_container
        thread_l = QVBoxLayout(thread_container)
        thread_l.setContentsMargins(8, 8, 8, 8)
        thread_l.setSpacing(6)

        self.scroll = ChatView()
        self.scroll.link_clicked.connect(self._on_chat_link_clicked)
        self.scroll.artifact_open_requested.connect(self._open_workspace_artifact)
        self.scroll.artifact_reveal_requested.connect(self._reveal_workspace_artifact)
        self.scroll.artifact_preview_requested.connect(self._preview_workspace_artifact)
        self.scroll.artifact_diff_requested.connect(self._show_artifact_diff)
        # 空对话时的上手引导（有消息后自动隐藏）
        from ui.page_chrome import make_empty_state
        self.thread_empty = make_empty_state(
            '今天想让 Agent 做什么？',
            '左下角「绑定目录」选好项目文件夹，在下方用一句话描述任务，'
            '例如“读取 README 并总结模块结构”。',
            'workbench',
        )
        self.thread_empty.setObjectName('agent-empty-hero')
        hero_layout = self.thread_empty.layout()
        chips = QWidget(self.thread_empty)
        chips.setObjectName('agent-suggestions')
        chips.setMaximumWidth(720)
        chips_grid = QGridLayout(chips)
        chips_grid.setContentsMargins(0, 14, 0, 0)
        chips_grid.setHorizontalSpacing(10)
        chips_grid.setVerticalSpacing(10)
        self.suggestion_buttons = []
        for index in range(4):
            button = QPushButton(chips)
            button.setObjectName('agent-suggestion')
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumWidth(0)
            button.setSizePolicy(QSizePolicy.Policy.Ignored, button.sizePolicy().verticalPolicy())
            button.clicked.connect(lambda _checked=False, b=button: self._use_suggestion(b))
            chips_grid.addWidget(button, index // 2, index % 2)
            self.suggestion_buttons.append(button)
        chips.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        chips_row = QHBoxLayout()
        chips_row.addStretch(1)
        chips_row.addWidget(chips, 100)
        chips_row.addStretch(1)
        hero_layout.insertLayout(hero_layout.count() - 1, chips_row)
        thread_l.addWidget(self.thread_empty, 1)
        thread_l.addWidget(self.scroll, 1)
        self.scroll.hide()
        center_l.addWidget(thread_container, 1)

        from ui.llm_status_banner import LlmStatusBanner
        banner_host = QWidget()
        banner_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        banner_row = QHBoxLayout(banner_host)
        banner_row.setContentsMargins(0, 0, 0, 0)
        banner_row.addStretch(1)
        self.llm_banner = LlmStatusBanner(banner_host, language=self.language)
        self.llm_banner.setMaximumWidth(900)
        self.llm_banner.open_settings_requested.connect(self._request_open_model_settings)
        self.llm_banner.switch_model_requested.connect(self._switch_to_fallback_model)
        self.llm_banner.retry_requested.connect(self._ping_current_model)
        self.llm_banner.import_requested.connect(self._import_connections_from_banner)
        self.llm_banner.close_btn.clicked.connect(lambda: banner_host.hide())
        banner_row.addWidget(self.llm_banner, 100)
        banner_row.addStretch(1)
        banner_host.hide()
        self._llm_banner_host = banner_host
        center_l.addWidget(banner_host, 0)

        composer_container = QFrame()
        composer_container.setObjectName('agent-composer-card')
        composer_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.composer_card = composer_container
        composer_l = QVBoxLayout(composer_container)
        composer_l.setContentsMargins(12, 10, 12, 10)
        composer_l.setSpacing(6)

        from ui.chat_kit.attachments import ComposerAttachmentStrip
        self.attachment_strip = ComposerAttachmentStrip(composer_container)
        self.attachment_strip.remove_requested.connect(self._remove_attachment)
        composer_l.addWidget(self.attachment_strip)

        self.attachment_bar = QLabel()
        self.attachment_bar.setObjectName('field-hint')
        self.attachment_bar.setWordWrap(True)
        self.attachment_bar.hide()
        composer_l.addWidget(self.attachment_bar)

        self._selected_skill = None
        self.skill_chip = QPushButton()
        apply_button(self.skill_chip, 'secondary', compact=True)
        self.skill_chip.clicked.connect(lambda: self._select_skill(None))
        self.skill_chip.hide()
        composer_l.addWidget(self.skill_chip, 0, Qt.AlignmentFlag.AlignLeft)

        self.context_budget_label = QLabel()
        self.context_budget_label.setObjectName('agent-context-budget-status')
        self.context_budget_label.setWordWrap(False)
        self.context_budget_label.setMinimumWidth(0)
        self.context_budget_label.hide()
        composer_l.addWidget(self.context_budget_label)

        from ui.chat_kit.composer import (
            ChatComposerInput,
            ModelPillButton,
            install_autogrow_plain_edit,
            install_composer_drop_target,
        )
        self.input = ChatComposerInput()
        self.input.setObjectName('agent-composer-input')
        self.input.setFrameShape(QFrame.Shape.NoFrame)
        self.input.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.input.images_pasted.connect(self._on_images_pasted)
        self.input.files_dropped.connect(self._on_files_dropped)
        install_composer_drop_target(composer_container, self._on_files_dropped)
        install_autogrow_plain_edit(self.input, min_height=46, max_height=168)
        install_ime_enter_guard(self.input, self._on_action_clicked)
        from ui.text_actions import install_text_actions
        install_text_actions(self.input, language=lambda: self.language)
        self.input.textChanged.connect(self._on_composer_draft_changed)
        composer_l.addWidget(self.input, 0)

        send_row = QHBoxLayout()
        send_row.setContentsMargins(0, 2, 0, 0)
        send_row.setSpacing(8)

        # "+" 菜单按钮（紧凑圆角图标按钮）
        self.add_attachment_btn = QToolButton()
        self.add_attachment_btn.setText('+')
        self.add_attachment_btn.setFixedSize(28, 28)
        self.add_attachment_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_attachment_btn.setToolTip('新建对话 / 添加文件或图片（支持 Ctrl+V 粘贴截图）')
        self.add_attachment_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.add_attachment_btn.setObjectName('chat-attach-btn')
        self.add_attachment_btn.setAccessibleName('对话与附件菜单')
        attach_menu = QMenu(self.add_attachment_btn)
        self.new_conv_action = attach_menu.addAction('新建对话', self._new_conversation)
        self.add_file_ref_action = attach_menu.addAction('添加工作区内文件引用', self._pick_workspace_file_ref)
        self.add_image_ref_action = attach_menu.addAction('添加图片（最多 4 张，≤3MB）…', self._pick_workspace_image_ref)
        attach_menu.addSeparator()
        self.clear_ref_action = attach_menu.addAction('清空附件', self._clear_attachments)
        self.skill_menu = attach_menu.addMenu('使用技能' if self.language == 'zh' else 'Use skill')
        self.skill_menu.aboutToShow.connect(self._reload_skill_menu)
        self.add_attachment_btn.setMenu(attach_menu)

        # 胶囊式模型选择器（点击向上弹出模型与执行方式菜单，选定模型直接展示在左下方）
        self.exec_mode_combo.hide()
        self.model_pill = ModelPillButton(
            self.model_combo,
            composer_container,
            extra_menu_builder=self._populate_model_popup_extras,
        )
        self.exec_mode_pill = QPushButton(composer_container)
        self.exec_mode_pill.setObjectName('agent-exec-mode-pill')
        self.exec_mode_pill.setFixedHeight(28)
        self.exec_mode_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.exec_mode_pill.clicked.connect(self._cycle_exec_mode)
        self.exec_mode_combo.currentIndexChanged.connect(lambda *_: self._sync_model_pill_mode())

        self.send_hint = QLabel(self)
        self.send_hint.setObjectName('field-hint')
        self.send_hint.setMinimumWidth(0)
        self.send_hint.setWordWrap(False)
        self.send_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.send_hint.hide()

        self.send_btn = QPushButton()
        apply_button(self.send_btn, 'primary', compact=True)
        self.send_btn.setFixedHeight(28)
        self.send_btn.clicked.connect(self._on_action_clicked)
        self.stop_btn = QPushButton(self)
        apply_button(self.stop_btn, 'secondary', compact=True)
        self.stop_btn.clicked.connect(self._stop)
        self.stop_btn.hide()

        self.context_meter_btn = ContextWindowPillButton(composer_container, language=self.language)
        self._base_instruction_tokens_cache: int | None = None

        send_row.addWidget(self.add_attachment_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        send_row.addWidget(self.model_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        send_row.addWidget(self.exec_mode_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        send_row.addStretch(1)
        send_row.addWidget(self.context_meter_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        send_row.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        composer_l.addLayout(send_row)

        composer_host = QWidget()
        composer_host.setObjectName('agent-composer-host')
        composer_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        composer_row = QHBoxLayout(composer_host)
        composer_row.setContentsMargins(0, 0, 0, 0)
        composer_row.addStretch(1)
        composer_container.setMaximumWidth(900)
        composer_row.addWidget(composer_container, 100)
        composer_row.addStretch(1)
        center_l.addWidget(composer_host, 0)
        split.addWidget(center_host)

        # 右栏：Codex 风格双页签审查面板（变更审查 Diff | 项目文件 + 预览）
        self.context_panel = QFrame()
        self.context_panel.setObjectName('agent-context-card')
        context_l = QVBoxLayout(self.context_panel)
        context_l.setContentsMargins(8, 8, 8, 8)
        context_l.setSpacing(6)

        self.inspector_tabs = QTabWidget(self.context_panel)
        self.inspector_tabs.setObjectName('agent-inspector-tabs')
        self.inspector_tabs.setDocumentMode(True)

        from ui.chat_kit.diff_panel import WorkspaceChangesWidget
        self.changes_panel = WorkspaceChangesWidget(self.inspector_tabs, language=self.language)
        self.changes_panel.more_requested.connect(self._load_more_changes)
        self.changes_panel.refresh_requested.connect(lambda: self._refresh_workspace_changes(force=True))
        self.changes_panel.open_file_requested.connect(self._open_workspace_artifact)
        self.changes_panel.reveal_file_requested.connect(self._reveal_workspace_artifact)
        self.changes_panel.rollback_run_requested.connect(self._rollback_run_changes)

        self.context_split = QSplitter(Qt.Orientation.Vertical)
        self.context_split.setChildrenCollapsible(False)
        self.context_split.setHandleWidth(12)
        self.context_split.setProperty('prismGutter', True)

        # 项目文件树
        tree_box = QWidget()
        tree_l = QVBoxLayout(tree_box)
        tree_l.setContentsMargins(0, 4, 0, 0)
        tree_l.setSpacing(4)
        self.project_title = QLabel('项目文件')
        self.project_title.setObjectName('field-hint')
        tree_l.addWidget(self.project_title)
        self.project_tree = QTreeWidget()
        self.project_tree.setHeaderHidden(True)
        self.project_tree.setIndentation(14)
        self.project_tree.setIconSize(QSize(15, 15))
        self.project_tree.itemExpanded.connect(self._on_tree_item_expanded)
        self.project_tree.itemDoubleClicked.connect(self._on_tree_double_click)
        tree_l.addWidget(self.project_tree, 1)
        self.context_split.addWidget(tree_box)

        # 预览区
        prev_box = QWidget()
        prev_l = QVBoxLayout(prev_box)
        prev_l.setContentsMargins(0, 0, 0, 0)
        prev_l.setSpacing(4)
        self.preview_title = QLabel('预览')
        self.preview_title.setObjectName('field-hint')
        prev_l.addWidget(self.preview_title)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setObjectName('detail-text')
        prev_l.addWidget(self.preview, 1)
        self.context_split.addWidget(prev_box)

        install_splitter_prefs(
            self.context_split,
            defaults=[260, 260],
            page_id='agent-workbench',
            tab_id='context_v2',
            min_sizes=[100, 100],
            accessible_name='Agent 项目文件与预览分隔',
        )
        self.inspector_tabs.addTab(self.changes_panel, '变更审查')
        self.inspector_tabs.addTab(self.context_split, '项目文件')
        self.inspector_tabs.currentChanged.connect(self._sync_inspector_toggle_buttons)
        context_l.addWidget(self.inspector_tabs, 1)
        split.addWidget(self.context_panel)

        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setStretchFactor(2, 0)
        install_splitter_prefs(
            split,
            defaults=[240, 620, 380],
            defaults_for_extent=lambda extent: [240, max(360, extent - 620), 380],
            page_id='agent-workbench',
            tab_id='main_v2',
            min_sizes=[140, 360, 260],
            accessible_name='工作台三栏分隔',
        )
        root.addWidget(split, 1)
        self._split = split
        self.context_panel.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._send_hint_resize_pending:
            return
        self._send_hint_resize_pending = True
        QTimer.singleShot(0, self._sync_send_hint_minimum)

    def _sync_send_hint_minimum(self):
        self._send_hint_resize_pending = False
        hint = getattr(self, 'send_hint', None)
        if hint is not None:
            line_height = max(18, int(hint.fontMetrics().height()))
            hint.setMinimumHeight(line_height)
        flt = getattr(self.input, '_autogrow_filter', None)
        if flt is not None:
            flt.sync()

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        self.skill_menu.setTitle('使用技能' if zh else 'Use skill')
        self._select_skill(self._selected_skill)
        self.page_title.setText('Agent 工作台' if zh else 'Agent Workbench')
        self.page_subtitle.setText(
            '绑定项目目录，运行受控任务（只读写工作文件夹内文件）' if zh else
            'Bind a project folder and run controlled tasks (workspace files only)'
        )
        ws_dir = self._workspace_session.get('workspace_dir') if self._workspace_session else ''
        self._set_workspace_dir_label(ws_dir)
        if hasattr(self, 'sidebar_toggle_btn'):
            self.sidebar_toggle_btn.setToolTip('收起 / 展开工作区侧栏' if zh else 'Toggle workspace sidebar')
        if hasattr(self, 'open_dir_btn'):
            self.open_dir_btn.setToolTip('在资源管理器中打开目录' if zh else 'Open folder in Explorer')
        self.new_ws_btn.setText('＋  新对话' if zh else '＋  New chat')
        self.retry_save_btn.setText('重试保存' if zh else 'Retry save')
        self.new_btn.setText('＋ 新建' if zh else '+ New')
        self.new_btn.setToolTip('新建工作区' if zh else 'Create new workspace')
        self.space_new_btn.setToolTip('在当前工作区新建对话' if zh else 'New conversation in current workspace')
        self.context_toggle_btn.setText('项目文件' if zh else 'Files')
        self.context_toggle_btn.setToolTip('显示/隐藏项目文件与预览面板' if zh else 'Toggle project files and preview panel')
        if hasattr(self, 'inspector_tabs'):
            self.inspector_tabs.setTabText(0, '变更审查' if zh else 'Changes')
            self.inspector_tabs.setTabText(1, '项目文件' if zh else 'Files')
        if hasattr(self, 'changes_panel'):
            self.changes_panel.set_language(language)
        self._update_changes_header_pill(getattr(getattr(self, 'changes_panel', None), 'summary', None))
        self._set_conflict_button_count(self._conflict_count)
        self.space_title.setText('工作区' if zh else 'Workspaces')
        if hasattr(self, 'llm_banner'):
            self.llm_banner.set_language(language)
        self.space_search.setPlaceholderText('搜索工作区或对话…' if zh else 'Search workspaces or chats…')
        self.space_empty.setText(
            '还没有工作区。点「新建工作区」，或直接点上方「新对话」开始。' if zh else
            'No workspace yet. Create one, or start a new chat above.'
        )
        suggestions = (
            ('读取 README，总结项目模块结构', '读取 README 并总结这个项目的模块结构和入口。'),
            ('找入口类，讲清调用链', '找到保费计算的入口类，按调用顺序讲清楚主要调用链。'),
            ('解释报错日志的原因', '帮我分析下面这段报错日志可能的原因和排查方向：\n'),
            ('给指定类补单元测试', '给下面这个类补充单元测试（说明要覆盖的场景）：'),
        ) if zh else (
            ('Summarize the project structure', 'Read the README and summarize the modules and entry points.'),
            ('Trace a call chain', 'Find the entry class for premium calculation and explain the call chain.'),
            ('Explain an error log', 'Analyze the likely cause of this error log:\n'),
            ('Add unit tests', 'Add unit tests for this class (list the cases to cover):'),
        )
        for button, (label, prompt) in zip(self.suggestion_buttons, suggestions):
            button.setText(label)
            button.setToolTip(prompt)
            button.setProperty('prompt', prompt)
        self.project_title.setText('项目文件' if zh else 'Files')
        self.preview_title.setText('预览' if zh else 'Preview')
        self.send_hint.setText('Enter 发送 · Alt+Enter 换行' if zh else 'Enter: send · Alt+Enter: newline')
        # Reserve the actual wrapped height so a narrow composer does not
        # overlap the input area when the keyboard hint spans multiple lines.
        self._sync_send_hint_minimum()
        self.new_conv_action.setText('新建对话' if zh else 'New conversation')
        self.add_file_ref_action.setText('添加文件引用' if zh else 'Reference file')
        self.add_image_ref_action.setText(
            f'添加图片（最多 {MAX_VISION_ATTACHMENTS_PER_TURN} 张，≤{MAX_VISION_ATTACHMENT_BYTES // (1024 * 1024)}MB）…'
            if zh else
            f'Attach image (max {MAX_VISION_ATTACHMENTS_PER_TURN}, ≤{MAX_VISION_ATTACHMENT_BYTES // (1024 * 1024)}MB)…'
        )
        self.clear_ref_action.setText('清空附件' if zh else 'Clear attachments')
        self.input.setPlaceholderText(
            '描述任务…（Enter 发送，Alt+Enter 换行，支持 Ctrl+V 粘贴截图）'
            if zh else
            'Describe task… (Enter to send, Alt+Enter for newline, Ctrl+V paste screenshot)'
        )
        self._update_exec_mode_options()
        if hasattr(self, 'context_meter_btn'):
            self.context_meter_btn.set_language(language)
        if self._context_budget_state is not None:
            self._show_context_budget_state(self._context_budget_state)
        else:
            self._refresh_context_meter_preview()
        self._sync_running_state()

    def _update_exec_mode_options(self):
        zh = self.language == 'zh'
        self.exec_mode_combo.blockSignals(True)
        self.exec_mode_combo.clear()
        self.exec_mode_combo.addItem('直接执行' if zh else 'Run directly', False)
        self.exec_mode_combo.addItem('先列计划' if zh else 'Plan first', True)
        self.exec_mode_combo.setCurrentIndex(1 if self._plan_confirm else 0)
        self.exec_mode_combo.hide()
        self.exec_mode_combo.blockSignals(False)
        # Keep every translated option readable at narrow window sizes. The
        # generic enum metric has a 160px cap, which clips the English labels.
        from PyQt6.QtGui import QFontMetrics
        self.exec_mode_combo.ensurePolished()
        longest_text = max(
            QFontMetrics(self.exec_mode_combo.font()).horizontalAdvance(
                self.exec_mode_combo.itemText(index)
            )
            for index in range(self.exec_mode_combo.count())
        )
        # 样式表固定占用约 83px：左内边距 + 右侧下拉区 38 + 边框/焦点环；
        # 不用 subControlRect（未布局时按默认 640px 宽计算，会把余量算成几百像素）。
        required_width = longest_text + 88
        self.exec_mode_combo.setMaximumWidth(max(160, required_width))
        self.exec_mode_combo.setMinimumWidth(required_width)
        # 工具条按钮至少保留文字宽度，窄窗口时由模型下拉收缩让位
        for button in (self.context_toggle_btn, self.conflicts_btn, self.new_btn):
            button.ensurePolished()
            button.setMinimumWidth(button.sizeHint().width())
        self._update_exec_mode_tooltips()

    def _use_suggestion(self, button):
        """示例任务：填入输入框并聚焦，由用户补充后再发送。"""
        prompt = str(button.property('prompt') or button.text() or '')
        self.input.setPlainText(prompt)
        cursor = self.input.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.input.setTextCursor(cursor)
        self.input.setFocus()

    def _filter_space_tree(self, text: str = ''):
        needle = str(text or '').strip().casefold()
        for row in range(self.space_tree.topLevelItemCount()):
            top = self.space_tree.topLevelItem(row)
            top_match = not needle or needle in top.text(0).casefold()
            any_child = False
            for k in range(top.childCount()):
                child = top.child(k)
                match = top_match or needle in child.text(0).casefold()
                child.setHidden(not match)
                any_child = any_child or match
            top.setHidden(not (top_match or any_child))
            if needle and any_child:
                top.setExpanded(True)

    def _toggle_sidebar(self):
        visible = not self.space_card.isVisible()
        self.space_card.setVisible(visible)
        if hasattr(self, 'sidebar_toggle_btn'):
            self.sidebar_toggle_btn.setChecked(visible)

    def _open_bound_directory(self):
        ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '').strip()
        if ws_dir and os.path.isdir(ws_dir):
            from PyQt6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl.fromLocalFile(ws_dir))

    @staticmethod
    def _conv_dot_icon(active: bool) -> QIcon:
        from PyQt6.QtGui import QPainter, QPixmap
        icon = QIcon()
        for scale in (1, 2):
            px = 14 * scale
            pix = QPixmap(px, px)
            pix.fill(Qt.GlobalColor.transparent)
            p = QPainter(pix)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor('#6C58D9' if active else '#C6BFE0'))
            r = (3.4 if active else 2.2) * scale
            cx = px * 0.5
            cy = px * 0.5
            p.drawEllipse(QPointF(cx, cy), r, r)
            p.end()
            if scale > 1:
                pix.setDevicePixelRatio(float(scale))
            icon.addPixmap(pix)
        return icon

    def _set_workspace_dir_label(self, workspace_dir: str | None):
        """Render clean workspace directory card + header pill with crisp folder icons."""
        from PyQt6.QtGui import QFontMetrics
        from ui.file_icons import file_type_icon
        from ui.icons import qicon as _ui_qicon

        path = str(workspace_dir or '').strip()
        zh = self.language == 'zh'
        bound = bool(path and os.path.isdir(path))
        has_path = bool(path)
        folder_ico = file_type_icon('', is_dir=True) if has_path else _ui_qicon('folder-open', size=16)

        header_btn = getattr(self, 'header_dir_btn', None)
        if header_btn is not None:
            header_btn.setIcon(folder_ico)
            if has_path:
                name = os.path.basename(os.path.normpath(path)) or path
                fm = QFontMetrics(header_btn.font())
                short_name = fm.elidedText(name, Qt.TextElideMode.ElideMiddle, 210)
                header_btn.setText(short_name)
                header_btn.setToolTip(
                    ('已绑定项目目录：' if zh else 'Bound folder: ')
                    + os.path.normpath(path)
                    + ('\n点击更换工作区目录' if zh else '\nClick to change workspace folder')
                )
            else:
                header_btn.setText('绑定项目目录' if zh else 'Bind folder')
                header_btn.setToolTip('选择 Agent 可读写的项目文件夹' if zh else 'Choose the project folder')

        if hasattr(self, 'dir_icon_label'):
            self.dir_icon_label.setPixmap(folder_ico.pixmap(QSize(16, 16)))
        if hasattr(self, 'workspace_dir_card'):
            self.workspace_dir_card.setProperty('bound', has_path)
            self.workspace_dir_card.style().unpolish(self.workspace_dir_card)
            self.workspace_dir_card.style().polish(self.workspace_dir_card)
        if hasattr(self, 'open_dir_btn'):
            self.open_dir_btn.setVisible(bound)

        self.bind_dir_btn.setProperty('primaryBind', not has_path)
        self.bind_dir_btn.setText(
            ('更换' if has_path else '绑定目录') if zh else ('Change' if has_path else 'Bind')
        )
        self.bind_dir_btn.setToolTip(
            ('更换当前工作区绑定的项目目录' if has_path else '选择当前工作区的项目目录')
            if zh else
            ('Change workspace project folder' if has_path else 'Bind workspace project folder')
        )
        self.bind_dir_btn.style().unpolish(self.bind_dir_btn)
        self.bind_dir_btn.style().polish(self.bind_dir_btn)

        if not has_path:
            if hasattr(self, 'dir_name_label'):
                self.dir_name_label.setText('未绑定项目目录' if zh else 'No folder bound')
                self.dir_name_label.setToolTip('')
            hint = '点击右侧「绑定目录」指定读写范围' if zh else 'Bind a local folder to enable file tools'
            self.dir_label.setText(hint)
            self.dir_label.setToolTip(hint)
            return

        normalized = os.path.normpath(path)
        folder_name = os.path.basename(normalized) or normalized
        if hasattr(self, 'dir_name_label'):
            fm_name = QFontMetrics(self.dir_name_label.font())
            self.dir_name_label.setText(fm_name.elidedText(folder_name, Qt.TextElideMode.ElideMiddle, 128))
            self.dir_name_label.setToolTip(normalized)

        fm_path = QFontMetrics(self.dir_label.font())
        avail_w = max(168, (self.space_card.width() - 40) if hasattr(self, 'space_card') and self.space_card.width() > 120 else 200)
        elided_path = fm_path.elidedText(normalized, Qt.TextElideMode.ElideMiddle, avail_w)
        self.dir_label.setText(elided_path)
        self.dir_label.setToolTip(('已绑定目录：' if zh else 'Bound folder: ') + normalized)

    def _update_exec_mode_tooltips(self):
        zh = self.language == 'zh'
        tip_direct = (
            '查询、搜索、读取无需确认；新增、修改、删除及运行可能写入文件的测试命令必须确认。'
            if zh else
            'Read-only actions run directly. Creating, editing, deleting and executing project tests require approval.'
        )
        tip_plan = (
            '先展示计划再执行；只读操作无需确认，新增、修改、删除仍须逐项确认。'
            if zh else
            'Show the plan first. Only actions that may change files or data require approval.'
        )
        self.exec_mode_combo.setItemData(0, tip_direct, Qt.ItemDataRole.ToolTipRole)
        if self.exec_mode_combo.count() > 1:
            self.exec_mode_combo.setItemData(1, tip_plan, Qt.ItemDataRole.ToolTipRole)
        current_tip = tip_plan if self._plan_confirm else tip_direct
        self.exec_mode_combo.setToolTip(current_tip)
        self._sync_exec_mode_pill()
        if hasattr(self, 'model_pill'):
            self._sync_model_pill_mode()

    def _intranet_plan_skip(self) -> bool:
        """Intranet mode runs directly instead of showing a plan first."""
        try:
            from tools.intranet_mode import is_intranet_open
            return bool(is_intranet_open())
        except Exception:
            return False

    def _on_exec_mode_changed(self, index: int):
        if self._closing or self._agent_worker is not None or self._vision_worker is not None:
            self.exec_mode_combo.blockSignals(True)
            self.exec_mode_combo.setCurrentIndex(int(self._plan_confirm))
            self.exec_mode_combo.blockSignals(False)
            return
        requested = bool(self.exec_mode_combo.itemData(index))
        if self._workspace_session:
            try:
                updated = update_workspace(self._workspace_session['id'], {'plan_confirm': requested})
                if not updated:
                    raise OSError('工作区已不存在')
            except (OSError, ValueError) as exc:
                self.exec_mode_combo.blockSignals(True)
                self.exec_mode_combo.setCurrentIndex(int(self._plan_confirm))
                self.exec_mode_combo.blockSignals(False)
                show_warning(self, self._title(), redact_error(str(exc)))
                return
            self._workspace_session = updated
        self._plan_confirm = requested
        self._update_exec_mode_tooltips()

    def _sync_exec_mode_pill(self):
        pill = getattr(self, 'exec_mode_pill', None)
        if pill is None:
            return
        zh = self.language == 'zh'
        plan_mode = bool(self._plan_confirm)
        pill.setText(('📋 先列计划' if plan_mode else '⚡ 直接执行') if zh else ('📋 Plan first' if plan_mode else '⚡ Auto'))
        pill.setProperty('planMode', plan_mode)
        pill.setToolTip(
            (
                '当前为「先列计划」：先输出计划再执行，点击切换为直接执行'
                if plan_mode else
                '当前为「直接执行」：只读操作自动运行，写入/删除仍需确认；点击切换为先列计划'
            ) if zh else (
                'Plan first mode; click to switch to Auto' if plan_mode else 'Auto mode; click to switch to Plan first'
            )
        )
        pill.style().unpolish(pill)
        pill.style().polish(pill)

    def _cycle_exec_mode(self):
        if self._closing or self._agent_worker is not None or self._vision_worker is not None:
            return
        next_idx = 0 if self._plan_confirm else 1
        self.exec_mode_combo.setCurrentIndex(next_idx)
        self._sync_exec_mode_pill()

    def _sync_inspector_toggle_buttons(self, *_args):
        visible = self.context_panel.isVisible()
        idx = self.inspector_tabs.currentIndex() if hasattr(self, 'inspector_tabs') else 1
        if hasattr(self, 'changes_toggle_btn'):
            self.changes_toggle_btn.setChecked(visible and idx == 0)
        self.context_toggle_btn.setChecked(visible and idx == 1)

    def _toggle_changes_panel(self, checked: bool | None = None):
        if not hasattr(self, 'inspector_tabs'):
            return
        currently_showing_changes = self.context_panel.isVisible() and self.inspector_tabs.currentIndex() == 0
        want_open = (not currently_showing_changes) if checked is None else bool(checked)
        if want_open:
            self.inspector_tabs.setCurrentIndex(0)
            self.context_panel.show()
            self._refresh_workspace_changes(force=False)
        else:
            self.context_panel.hide()
        self._sync_inspector_toggle_buttons()

    def _toggle_context_panel(self, checked: bool | None = None):
        if hasattr(self, 'inspector_tabs'):
            currently_showing_files = self.context_panel.isVisible() and self.inspector_tabs.currentIndex() == 1
            want_open = (not currently_showing_files) if checked is None else bool(checked)
            if want_open:
                self.inspector_tabs.setCurrentIndex(1)
                self.context_panel.show()
            else:
                self.context_panel.hide()
            self._sync_inspector_toggle_buttons()
            return
        if checked is None:
            checked = not self.context_panel.isVisible()
        self.context_panel.setVisible(checked)
        self.context_toggle_btn.setChecked(checked)

    def _update_changes_header_pill(self, summary) -> None:
        btn = getattr(self, 'changes_toggle_btn', None)
        if btn is None:
            return
        zh = self.language == 'zh'
        count = len(summary.entries) if summary is not None else 0
        added = int(getattr(summary, 'total_added', 0) or 0)
        removed = int(getattr(summary, 'total_removed', 0) or 0)
        has_changes = count > 0
        if has_changes:
            partial = getattr(summary, 'remaining_candidates', 0) > 0
            delta_parts = []
            if added > 0:
                delta_parts.append(f'+{added}')
            if removed > 0:
                delta_parts.append(f'-{removed}')
            delta_str = ('  ' + ' '.join(delta_parts)) if delta_parts else ''
            if partial:
                count = f'{count}…'
            btn.setText((f'变更 {count}{delta_str}') if zh else (f'Changes {count}{delta_str}'))
            btn.setToolTip(
                f'当前已加载 {count} 个文件变更（+{added} / -{removed}），点击审查 Diff'
                if zh else f'{count} changed files (+{added} / -{removed}); click to inspect diff'
            )
        else:
            btn.setText('变更' if zh else 'Changes')
            btn.setToolTip('查看工作区文件变动与代码 Diff' if zh else 'Inspect workspace file changes and diffs')
        btn.setProperty('hasChanges', has_changes)
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    def _load_more_changes(self):
        self._changes_limit += 80
        self._refresh_workspace_changes(force=True)

    def _refresh_workspace_changes(self, *, force: bool = True, select_rel: str = '', auto_open_if_changed: bool = False):
        if self._closing:
            return
        ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '').strip()
        if not ws_dir or not os.path.isdir(ws_dir):
            from tools.workbench.workspace_changes import WorkspaceChangeSummary
            empty = WorkspaceChangeSummary(workspace_dir='')
            if hasattr(self, 'changes_panel'):
                self.changes_panel.set_summary(empty)
            self._update_changes_header_pill(empty)
            return
        if select_rel:
            self._pending_diff_select_rel = select_rel
        self._auto_open_changes_after_scan = bool(auto_open_if_changed)
        if not force and self._changes_worker is not None and self._changes_worker.isRunning():
            return
        self._changes_scan_gen += 1
        gen = self._changes_scan_gen
        if hasattr(self, 'changes_panel'):
            self.changes_panel.set_loading(True)
        if self._changes_worker is not None and self._changes_worker.isRunning():
            self._changes_worker.requestInterruption()
            self._stale_changes_workers.append(self._changes_worker)
        worker = _WorkspaceChangesWorker(gen, ws_dir, limit=self._changes_limit, select_rel=select_rel)
        self._changes_worker = worker
        worker.completed.connect(self._on_workspace_changes_ready, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(lambda w=worker: self._on_changes_worker_finished(w), Qt.ConnectionType.QueuedConnection)
        worker.start()

    def _on_changes_worker_finished(self, worker: QThread):
        if worker in self._stale_changes_workers:
            self._stale_changes_workers.remove(worker)
        if self._changes_worker is worker:
            self._changes_worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

        self._finish_shutdown_if_idle()

    def _on_workspace_changes_ready(self, gen: int, ws_dir: str, summary):
        if self._closing or gen != self._changes_scan_gen:
            return
        cur_ws = str((self._workspace_session or {}).get('workspace_dir') or '').strip()
        if not cur_ws or os.path.normcase(os.path.realpath(cur_ws)) != os.path.normcase(os.path.realpath(ws_dir)):
            return
        select_rel = self._pending_diff_select_rel
        self._pending_diff_select_rel = ''
        auto_open = bool(getattr(self, '_auto_open_changes_after_scan', False))
        self._auto_open_changes_after_scan = False
        if hasattr(self, 'changes_panel'):
            self.changes_panel.set_loading(False)
            self.changes_panel.set_summary(summary, select_rel=select_rel)
        self._update_changes_header_pill(summary)
        if auto_open and summary is not None and summary.entries:
            self.inspector_tabs.setCurrentIndex(0)
            self.context_panel.show()
            if select_rel:
                self.changes_panel.select_file(select_rel)
            self._sync_inspector_toggle_buttons()

    def _show_artifact_diff(self, rel_path: str):
        """Jump straight to Codex Diff Inspector for the clicked file."""
        if not hasattr(self, 'inspector_tabs') or not hasattr(self, 'changes_panel'):
            self._preview_workspace_artifact(rel_path)
            return
        self.inspector_tabs.setCurrentIndex(0)
        self.context_panel.show()
        self._sync_inspector_toggle_buttons()
        if not self.changes_panel.select_file(rel_path):
            self._refresh_workspace_changes(force=True, select_rel=rel_path)

    def _is_path_within_workspace(self, path: str, workspace_dir: str = '') -> bool:
        """检查路径（规范化真实物理路径）是否严格位于当前绑定的工作空间目录内。

        防止 Windows junction / symlink / 相对路径逃逸出工作区。
        """
        if not path:
            return False
        ws_dir = workspace_dir or (self._workspace_session.get('workspace_dir') if self._workspace_session else '')
        if not ws_dir and hasattr(self, 'project_tree') and self.project_tree.topLevelItemCount() > 0:
            root_item = self.project_tree.topLevelItem(0)
            root_path = root_item.data(0, Qt.ItemDataRole.UserRole)
            if root_path and isinstance(root_path, str):
                ws_dir = root_path
        if not ws_dir:
            return False
        try:
            real_ws = os.path.realpath(os.path.abspath(ws_dir))
            real_path = os.path.realpath(os.path.abspath(path))
            norm_ws = os.path.normcase(real_ws)
            norm_path = os.path.normcase(real_path)

            if norm_path == norm_ws:
                return True

            common = os.path.normcase(os.path.commonpath([norm_ws, norm_path]))
            if common != norm_ws:
                return False

            rel = os.path.relpath(norm_path, norm_ws)
            return not rel.startswith('..') and rel != '..'
        except (ValueError, OSError, TypeError):
            # 跨盘符（如 C:\ 和 D:\）或非法路径抛出异常时一律拒绝
            return False

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        set_subtitle_visible(self.page_subtitle, low_height)

    def _title(self) -> str:
        return 'Agent 工作台' if self.language == 'zh' else 'Agent Workbench'

    # ── 模型选择 ──────────────────────────────────────────────────────────

    def _populate_model_popup_extras(self, menu: QMenu):
        zh = self.language == 'zh'
        if self.exec_mode_combo.count() > 0:
            menu.addSeparator()
            sec = menu.addAction('执行方式' if zh else 'Execution mode')
            sec.setEnabled(False)
            cur = self.exec_mode_combo.currentIndex()
            for idx in range(self.exec_mode_combo.count()):
                label = self.exec_mode_combo.itemText(idx)
                prefix = '✓  ' if idx == cur else '    '
                act = menu.addAction(f'{prefix}{label}')
                act.triggered.connect(lambda _checked=False, i=idx: self.exec_mode_combo.setCurrentIndex(i))
        menu.addSeparator()
        ping_act = menu.addAction('⚡ 测试当前模型连通性' if zh else '⚡ Test model connectivity')
        ping_act.setEnabled(self.model_combo.count() > 0 and self._ping_worker is None)
        ping_act.triggered.connect(self._ping_current_model)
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

    def _ping_current_model(self):
        if self._closing or self._ping_worker is not None:
            return
        model = self._current_model()
        if model is None:
            self.refresh_llm_health_banner()
            return
        cfg = dict(model)
        cfg['enabled'] = True
        if hasattr(self, 'llm_banner') and self.llm_banner.mode == 'outage':
            self.llm_banner.set_retrying(True)
        self._set_transient_status('正在测试当前模型连通性…' if self.language == 'zh' else 'Testing model connectivity…')
        worker = _AgentPingWorker(cfg)
        self._ping_worker = worker
        worker.completed.connect(lambda payload, w=worker: self._on_agent_ping_done(payload, w))
        worker.finished.connect(lambda w=worker: self._on_agent_ping_finished(w))
        worker.start()

    def _on_agent_ping_done(self, payload: dict, worker=None):
        if self._closing or (worker is not None and self._ping_worker is not None and worker is not self._ping_worker):
            return
        if worker is not None and (worker is not self._ping_worker or worker.cfg != self._current_model()):
            if hasattr(self, 'llm_banner'):
                self.llm_banner.set_retrying(False)
            if getattr(self, '_transient_text', '') in ('正在测试当前模型连通性…', 'Testing model connectivity…'):
                self._clear_transient_status()
            return
        zh = self.language == 'zh'
        if hasattr(self, 'llm_banner'):
            self.llm_banner.set_retrying(False)
        data = payload if isinstance(payload, dict) else {}
        if data.get('ok'):
            elapsed = data.get('elapsed_ms')
            self._set_transient_status(
                f'模型连通正常（{elapsed} ms）' if zh and elapsed is not None else
                ('模型连通正常' if zh else 'Model connectivity OK')
            )
            self._hide_llm_banner()
        else:
            from tools.llm_health import classify_llm_error
            diag = data.get('diagnostic') or classify_llm_error(message=str(data.get('error') or ''))
            self._clear_transient_status()
            self.refresh_llm_health_banner(explicit_diagnostic=diag)

    def _on_agent_ping_finished(self, worker):
        if worker in self._stale_ping_workers:
            self._stale_ping_workers.remove(worker)
        if self._ping_worker is worker:
            self._ping_worker = None
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass

        self._finish_shutdown_if_idle()

    def _hide_llm_banner(self):
        if hasattr(self, 'llm_banner'):
            self.llm_banner.clear_banner()
        host = getattr(self, '_llm_banner_host', None)
        if host is not None:
            host.hide()

    def refresh_llm_health_banner(self, *, explicit_diagnostic=None):
        banner = getattr(self, 'llm_banner', None)
        host = getattr(self, '_llm_banner_host', None)
        if banner is None or host is None:
            return
        from tools.intranet_llm import load_model_catalog
        from tools.llm_health import get_model_health, list_healthy_fallbacks

        model = self._current_model()
        if model is None or not model.get('enabled') or not model.get('base_url'):
            catalog = load_model_catalog() or {}
            has_disabled = bool(catalog.get('items'))
            banner.show_no_model(has_disabled_profiles=has_disabled)
            host.show()
            return

        diag = explicit_diagnostic
        if diag is None:
            entry = get_model_health(model)
            if entry is not None and entry.status == 'down' and entry.last_error is not None:
                diag = entry.last_error
        if diag is None:
            self._hide_llm_banner()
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
        host.show()

    def _sync_model_pill_mode(self):
        pill = getattr(self, 'model_pill', None)
        if pill is None:
            return
        zh = self.language == 'zh'
        badge = ('需确认' if zh else 'Confirm') if self.exec_mode_combo.currentIndex() == 1 else ''
        pill.set_suffix_badge(badge)

    def _reload_models(self, select_id: str = ''):
        settings = load_settings()
        wanted = select_id or str(settings.get('model_chat_last_model_id') or '')
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for item in list_enabled_items():
            label = f"{item.get('name') or ''} · {item.get('model') or ''}"
            self.model_combo.addItem(label.strip(' ·'), item)
            if wanted and item.get('id') == wanted:
                self.model_combo.setCurrentIndex(self.model_combo.count() - 1)
        self.model_combo.blockSignals(False)
        if hasattr(self, 'model_pill'):
            self.model_pill.sync()
        self.refresh_llm_health_banner()
        self._refresh_context_meter_preview()

    def _on_model_changed(self, idx: int = 0):
        data = self._current_model()
        if data and data.get('id'):
            from config import load_settings, save_settings
            s = load_settings()
            s['model_chat_last_model_id'] = data.get('id')
            save_settings(s)
        self.refresh_llm_health_banner()
        self._refresh_context_meter_preview()

    def _current_model(self) -> dict | None:
        data = self.model_combo.currentData()
        return dict(data) if isinstance(data, dict) else None

    # ── 空间管理 ──────────────────────────────────────────────────────────

    def _select_workspace(self, ws_id: str, select_last_conv: bool = False):
        """按 id 加载一个空间到工作台（供进入/恢复用）。"""
        ws = load_workspace(ws_id)
        if not ws:
            return
        self._clear_context_budget_state()
        conv = self._active_conversation_of(ws)
        self._cancel_for_context_change(
            str(ws.get('id') or ''), str((conv or {}).get('id') or ''),
            str(ws.get('workspace_dir') or ''),
        )
        self._workspace_session = ws
        self._tool_calls = []
        self._plan_confirm = False if self._intranet_plan_skip() else bool(ws.get('plan_confirm'))
        self.exec_mode_combo.blockSignals(True)
        self.exec_mode_combo.setCurrentIndex(1 if self._plan_confirm else 0)
        self.exec_mode_combo.blockSignals(False)
        self._update_exec_mode_tooltips()
        ws_dir = ws.get('workspace_dir') or ''
        self._set_workspace_dir_label(ws_dir)
        if ws_dir:
            self._refresh_tree(ws_dir)
        else:
            self.project_tree.clear()
        self._render_conversation(ws, conv)
        self._refresh_space_tree(select_ws_id=ws.get('id'),
                                 select_conv_id=conv.get('id') if select_last_conv and conv else '')

    def _open_intranet_diagnostics(self):
        """Read-only diagnostics dialog; the outbound gate lives in the run call."""
        from ui.intranet_diagnostics_dialog import IntranetDiagnosticsDialog
        dialog = IntranetDiagnosticsDialog(self, getattr(self, 'language', 'zh'))
        dialog.exec()

    def _bind_directory(self):
        """绑定/更换工作文件夹。未建空间时自动先建一个并绑定。"""
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        from ui.file_dialog import get_existing_directory
        start = get_dialog_start_dir('agent_workspace', os.path.expanduser('~'))
        path = get_existing_directory(
            self,
            '选择工作文件夹' if self.language == 'zh' else 'Select folder',
            start,
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('agent_workspace', path, is_directory=True)
        if not self._workspace_session:
            ws = empty_workspace(title='新工作台' if self.language == 'zh' else 'New workspace')
            try:
                save_workspace(ws)
            except (OSError, ValueError) as exc:
                show_warning(self, self._title(), redact_error(str(exc)))
                return
            self._workspace_session = ws
            self._tool_calls = []
            self._plan_confirm = False
            self.exec_mode_combo.blockSignals(True)
            self.exec_mode_combo.setCurrentIndex(0)
            self.exec_mode_combo.blockSignals(False)
            self._update_exec_mode_tooltips()
        elif os.path.realpath(str(self._workspace_session.get('workspace_dir') or '')) != os.path.realpath(path):
            self._invalidate_active_task('workspace directory changed')
            self._clear_attachments()
        try:
            updated = update_workspace(self._workspace_session['id'], {'workspace_dir': path})
            if not updated:
                raise OSError('工作区已不存在')
        except (OSError, ValueError) as exc:
            show_warning(self, self._title(), redact_error(str(exc)))
            return
        self._workspace_session = updated
        self._set_workspace_dir_label(path)
        self._refresh_tree(path)
        self._render_conversation(self._workspace_session, self._active_conversation_of(self._workspace_session))
        self._refresh_space_tree(select_ws_id=self._workspace_session.get('id'))

    def _refresh_tree(self, workspace_dir: str):
        """刷新项目文件树根节点并懒加载首层。"""
        self.project_tree.blockSignals(True)
        self.project_tree.clear()
        if not workspace_dir or not os.path.isdir(workspace_dir) or not self._is_path_within_workspace(workspace_dir, workspace_dir):
            self.project_tree.blockSignals(False)
            return

        from ui.file_icons import file_type_icon
        root = QTreeWidgetItem(self.project_tree)
        root_name = os.path.basename(workspace_dir) or workspace_dir
        root.setText(0, root_name + '/')
        root.setIcon(0, file_type_icon('', is_dir=True))
        root.setData(0, Qt.ItemDataRole.UserRole, workspace_dir)
        self.project_tree.insertTopLevelItem(0, root)
        self._populate_dir_item(root, workspace_dir)
        root.setExpanded(True)
        self.project_tree.blockSignals(False)

    def _populate_dir_item(self, parent_item: QTreeWidgetItem, dir_path: str):
        """填充一个目录节点的直接子节点。"""
        while parent_item.childCount() > 0:
            parent_item.removeChild(parent_item.child(0))

        if not dir_path or not os.path.isdir(dir_path) or not self._is_path_within_workspace(dir_path):
            return

        try:
            entries = sorted(os.listdir(dir_path))
        except OSError:
            return

        for name in entries:
            if name.startswith('.') or name in IGNORED_DIR_NAMES:
                continue
            full = os.path.join(dir_path, name)
            # 安全检查：canonical target 必须在当前工作区内，否则不向树中添加
            if not self._is_path_within_workspace(full):
                continue
            is_dir = os.path.isdir(full)
            ext = os.path.splitext(name)[1].lower()
            if not is_dir and ext not in WHITELIST_EXTENSIONS:
                continue

            from ui.file_icons import file_type_icon
            item = QTreeWidgetItem(parent_item)
            item.setText(0, name + ('/' if is_dir else ''))
            item.setIcon(0, file_type_icon(name, is_dir=is_dir))
            item.setData(0, Qt.ItemDataRole.UserRole, full)
            if is_dir:
                placeholder = QTreeWidgetItem(item)
                placeholder.setData(0, Qt.ItemDataRole.UserRole, '')
                item.setExpanded(False)
            else:
                item.setToolTip(0, full)

    def _on_tree_item_expanded(self, item: QTreeWidgetItem):
        """目录节点展开时懒加载子节点。"""
        full = item.data(0, Qt.ItemDataRole.UserRole)
        if full and os.path.isdir(full) and self._is_path_within_workspace(full):
            if item.childCount() == 1 and not item.child(0).data(0, Qt.ItemDataRole.UserRole):
                self._populate_dir_item(item, full)

    def _on_tree_double_click(self, item: QTreeWidgetItem, column: int):
        """双击文件 → 在预览区显示内容（限白名单且 ≤200KB）；双击目录 → 切换展开/折叠。"""
        full = item.data(0, Qt.ItemDataRole.UserRole)
        if not full:
            return
        if not self._is_path_within_workspace(full):
            self.preview.setPlainText('该路径超出当前工作区，已拒绝读取。' if self.language == 'zh' else 'Path is outside current workspace; read denied.')
            return
        if os.path.isdir(full):
            item.setExpanded(not item.isExpanded())
            return
        workspace_dir = str((self._workspace_session or {}).get('workspace_dir') or '')
        try:
            size = os.path.getsize(full)
        except OSError:
            return
        from tools.document_reader import MAX_DOCUMENT_FILE_SIZE, is_document_file
        from tools.workbench.sandbox import MAX_FILE_SIZE as _WB_MAX_TEXT_SIZE
        is_doc = is_document_file(full)
        size_cap = MAX_DOCUMENT_FILE_SIZE if is_doc else _WB_MAX_TEXT_SIZE
        if size > size_cap:
            limit_label = f'{size_cap // (1024 * 1024)}MB'
            self.preview.setPlainText(
                f'文件超过 {limit_label} 限制（{size // 1024}KB），拒绝读取。' if self.language == 'zh'
                else f'File exceeds the {limit_label} limit ({size // 1024}KB); read denied.'
            )
            return
        try:
            from tools.agent_runtime import execute_tool
            relative_path = os.path.relpath(
                os.path.realpath(full), os.path.realpath(workspace_dir)
            ).replace('\\', '/')
            result = execute_tool('read_file', {'path': relative_path}, workspace_dir)
            if not result.get('ok'):
                content = str(result.get('error') or ('读取失败' if self.language == 'zh' else 'Read failed'))
            else:
                content = str(result.get('content') or result.get('data') or '')
        except Exception as e:
            content = f'读取失败: {e}' if self.language == 'zh' else f'Read failed: {e}'
        self.preview.setPlainText(content)

    # ── 空间（工作台任务）列表树 ─────────────────────────────────────────

    def _refresh_space_tree(self, select_ws_id: str = '', select_conv_id: str = ''):
        """刷新左栏空间树：顶层=工作台（矢量文件夹图标），子级=该空间下的对话记录。"""
        from ui.file_icons import file_type_icon
        from ui.icons import qicon as _ui_qicon

        self.space_tree.blockSignals(True)
        self.space_tree.clear()
        conflict_count = 0
        bound_icon = file_type_icon('', is_dir=True)
        unbound_icon = _ui_qicon('folder-open', size=16)
        active_dot = self._conv_dot_icon(True)
        idle_dot = self._conv_dot_icon(False)

        for meta in list_workspaces():
            ws_id = str(meta.get('id') or '')
            ws_dir = str(meta.get('workspace_dir') or '')
            ws_title = str(meta.get('title') or '空间')
            top = QTreeWidgetItem([ws_title])
            top.setIcon(0, bound_icon if ws_dir else unbound_icon)
            top_font = top.font(0)
            top_font.setWeight(QFont.Weight.DemiBold)
            top.setFont(0, top_font)
            top.setData(0, Qt.ItemDataRole.UserRole, {'kind': 'space', 'ws_id': ws_id})
            top.setToolTip(0, f'{ws_title}\n{ws_dir}' if ws_dir else f'{ws_title}\n（未绑定工作文件夹）')
            s = load_workspace(ws_id) or {}
            conflicts = s.get('conflicted_runs')
            if isinstance(conflicts, list):
                conflict_count += len(conflicts)
            convs = s.get('conversations') or []
            active_conv = s.get('active_conv_id')
            for i, conv in enumerate(convs):
                cid = str(conv.get('id') or f'c{i}')
                is_active = (cid == active_conv)
                ctitle = str(conv.get('title') or f'对话 {i + 1}')
                if ctitle.startswith('对话 ') or not conv.get('title'):
                    first = next(
                        (
                            str(m.get('display_content') or m.get('content') or '')
                            for m in conv.get('messages') or []
                            if isinstance(m, dict)
                            and m.get('role') == 'user'
                            and str(m.get('display_content') or m.get('content') or '').strip()
                        ),
                        '',
                    )
                    if first:
                        first = ' '.join(first.split())
                        ctitle = first if len(first) <= 18 else first[:17] + '…'
                child = QTreeWidgetItem([ctitle])
                child.setIcon(0, active_dot if is_active else idle_dot)
                child.setData(0, Qt.ItemDataRole.UserRole,
                              {'kind': 'conversation', 'ws_id': ws_id, 'conv_id': cid})
                child.setToolTip(0, f'{ctitle} · {len(conv.get("messages") or [])} 条消息')
                top.addChild(child)
            self.space_tree.addTopLevelItem(top)
            if ws_id == select_ws_id:
                top.setExpanded(True)
                if select_conv_id:
                    for k in range(top.childCount()):
                        child = top.child(k)
                        if child.data(0, Qt.ItemDataRole.UserRole).get('conv_id') == select_conv_id:
                            self.space_tree.setCurrentItem(child)
                            break
                else:
                    self.space_tree.setCurrentItem(top)
        self.space_tree.blockSignals(False)
        has_spaces = self.space_tree.topLevelItemCount() > 0
        self.space_tree.setVisible(has_spaces)
        self.space_search.setVisible(has_spaces)
        self.space_empty.setVisible(not has_spaces)
        if self.space_search.text():
            self._filter_space_tree(self.space_search.text())
        self._set_conflict_button_count(conflict_count)

    def _set_conflict_button_count(self, count: int):
        count = count if type(count) is int and count > 0 else 0
        self._conflict_count = count
        if not hasattr(self, 'conflicts_btn'):
            return
        zh = self.language == 'zh'
        self.conflicts_btn.setText(f'冲突 {count}' if zh else f'Conflicts {count}')
        self.conflicts_btn.setMinimumWidth(self.conflicts_btn.sizeHint().width())
        detail = (
            '查看因对话更新而单独保留的旧运行结果；只读，不会重放或执行。'
            if zh else
            'View stale run results kept separately after a conversation update. Read-only; nothing is replayed or run.'
        )
        self.conflicts_btn.setToolTip(detail)
        self.conflicts_btn.setAccessibleName(
            f'{"冲突运行结果" if zh else "Conflicted run results"}: {count}'
        )
        self.conflicts_btn.setEnabled(count > 0)
        self.conflicts_btn.setVisible(count > 0)

    def _conflict_viewer_bounds(self) -> QRect:
        screen = self.screen() or QApplication.primaryScreen()
        screen_bounds = screen.availableGeometry() if screen is not None else QRect(0, 0, 1024, 768)
        parent_origin = self.mapToGlobal(self.contentsRect().topLeft())
        parent_bounds = QRect(parent_origin, self.contentsRect().size())
        bounded = parent_bounds.intersected(screen_bounds)
        return bounded if bounded.isValid() and not bounded.isEmpty() else screen_bounds

    def _place_conflict_viewer(self, dialog: QDialog, bounds: QRect):
        # Leave room for native window decorations and stay within both the
        # embedded panel and the active screen's usable work area.
        width = max(1, min(760, bounds.width() - 48))
        height = max(1, min(560, bounds.height() - 64))
        dialog.setMaximumSize(width, height)
        dialog.resize(width, height)
        dialog.show()
        dialog.ensurePolished()
        dialog.winId()
        frame = dialog.frameGeometry()
        rightmost = bounds.right() - frame.width() + 1
        bottommost = bounds.bottom() - frame.height() + 1
        x = max(bounds.left(), min(frame.left(), rightmost))
        y = max(bounds.top(), min(frame.top(), bottommost))
        dialog.move(x, y)

    def _conflict_history_text(self, workspaces) -> str:
        zh = self.language == 'zh'
        sections = []
        used = 0
        truncated = False
        truncation_marker = '\n\n[内容已截断]' if zh else '\n\n[Content truncated]'
        content_limit = max(0, _CONFLICT_VIEWER_MAX_CHARS - len(truncation_marker))

        def append_section(text: str):
            nonlocal used, truncated
            if used >= content_limit:
                truncated = True
                return
            remaining = content_limit - used
            piece = text[:remaining]
            sections.append(piece)
            used += len(piece)
            if len(piece) < len(text):
                truncated = True

        role_labels = (
            {'user': '用户', 'assistant': '助手', 'tool': '工具'} if zh else
            {'user': 'User', 'assistant': 'Assistant', 'tool': 'Tool'}
        )
        record_index = 0
        for meta in workspaces:
            if not isinstance(meta, dict):
                continue
            ws_id = str(meta.get('id') or '')
            if not ws_id:
                continue
            workspace = load_workspace(ws_id) or {}
            conflicts = workspace.get('conflicted_runs')
            if not isinstance(conflicts, list):
                continue
            title = str(workspace.get('title') or ('工作区' if zh else 'Workspace'))
            for conflict in conflicts:
                record_index += 1
                record_label = f'第 {record_index} 条' if zh else f'Record {record_index}'
                append_section(
                    f'\n\n{record_label} · {title}\n'
                    + ('旧运行结果（只读历史记录）\n' if zh else 'Stale run result (read-only history)\n')
                )
                if not isinstance(conflict, dict):
                    append_section('记录格式无效。\n' if zh else 'Record is malformed.\n')
                    continue
                messages = conflict.get('messages')
                if not isinstance(messages, list):
                    append_section('没有可显示的消息。\n' if zh else 'No readable messages.\n')
                    continue
                shown = 0
                for message in messages:
                    if (not isinstance(message, dict)
                            or 'reasoning_content' in message):
                        continue
                    role = message.get('role')
                    content = message.get('content')
                    if role not in role_labels or not isinstance(content, str) or not content:
                        continue
                    append_section(f'\n[{role_labels[role]}]\n{content}\n')
                    shown += 1
                    if truncated:
                        break
                if not shown:
                    append_section('没有可显示的公开消息。\n' if zh else 'No readable public messages.\n')
                if truncated:
                    break
            if truncated:
                break
        if not sections:
            return '当前没有可显示的冲突记录。' if zh else 'There are no readable conflict records.'
        if truncated:
            sections.append(truncation_marker)
        return ''.join(sections).lstrip()

    def _open_conflict_viewer(self):
        current = self._conflict_viewer
        if current is not None:
            try:
                if current.isVisible():
                    current.raise_()
                    current.activateWindow()
                    return current
            except RuntimeError:
                self._conflict_viewer = None

        workspaces = list_workspaces()
        text = self._conflict_history_text(workspaces)
        dialog = QDialog(self)
        dialog.setObjectName('agent-conflict-viewer')
        dialog.setWindowTitle('冲突运行结果' if self.language == 'zh' else 'Conflicted run results')
        dialog.setModal(False)
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        explanation = QLabel(
            '这些旧结果只供查看；原始对话未被裁剪，历史工具调用不会重放。'
            if self.language == 'zh' else
            'These old results are for viewing only. Original conversations remain intact; historical tools are never replayed.'
        )
        explanation.setWordWrap(True)
        explanation.setObjectName('agent-conflict-viewer-explanation')
        layout.addWidget(explanation)
        viewer = QPlainTextEdit()
        viewer.setObjectName('agent-conflict-viewer-text')
        viewer.setReadOnly(True)
        viewer.setUndoRedoEnabled(False)
        viewer.setMinimumSize(0, 0)
        viewer.setPlainText(text)
        layout.addWidget(viewer, 1)
        close_button = QPushButton('关闭' if self.language == 'zh' else 'Close')
        close_button.clicked.connect(dialog.close)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(close_button)
        layout.addLayout(button_row)
        self._conflict_viewer = dialog
        dialog.finished.connect(lambda _result, target=dialog: self._clear_conflict_viewer(target))
        self._place_conflict_viewer(dialog, self._conflict_viewer_bounds())
        return dialog

    def _clear_conflict_viewer(self, dialog: QDialog):
        if self._conflict_viewer is dialog:
            self._conflict_viewer = None

    @staticmethod
    def _parse_context_budget_progress(content):
        if not isinstance(content, str):
            return None
        try:
            if len(content.encode('utf-8')) > 768:
                return None
            payload = json.loads(content)
        except (TypeError, ValueError, UnicodeError):
            return None
        if type(payload) is not dict:
            return None
        schema = payload.get('schema')
        if type(schema) is not int:
            return None
        if schema == 2:
            if set(payload) != _CONTEXT_BUDGET_V2_KEYS:
                return None
            if type(payload.get('status')) is not str or payload['status'] != 'blocked':
                return None
            if (type(payload.get('estimate_kind')) is not str
                    or payload['estimate_kind'] != 'serialized_request_utf8_bytes'):
                return None
            limit = payload.get('request_byte_limit')
            if (type(limit) is not int or limit < 1
                    or limit > _CONTEXT_BUDGET_MAX_REQUEST_BYTES):
                return None
            return dict(payload)
        if schema == 1:
            if set(payload) != _CONTEXT_BUDGET_KEYS:
                return None
        elif schema == 3:
            if not _CONTEXT_BUDGET_KEYS.issubset(payload) or not set(payload).issubset(_CONTEXT_BUDGET_KEYS | _CONTEXT_BUDGET_V3_OPTIONAL_KEYS):
                return None
            for opt_int in ('instructions_tokens', 'conversation_tokens', 'context_window_tokens', 'actual_prompt_tokens'):
                if opt_int in payload:
                    val = payload[opt_int]
                    if type(val) is not int or val < 0 or val > 10_000_000:
                        return None
            if 'calibrated' in payload and type(payload['calibrated']) is not bool:
                return None
        else:
            return None
        status = payload.get('status')
        if type(status) is not str or status not in {'ready', 'blocked', 'deferred'}:
            return None
        estimate_kind = payload.get('estimate_kind')
        if type(estimate_kind) is not str or estimate_kind not in {
            'heuristic_utf8_bytes', 'offline_weighted_tokens', 'not_estimated',
        }:
            return None
        if type(payload.get('context_window_known')) is not bool:
            return None
        limits = {
            'input_estimate': 10_000_000,
            'output_reserve': 10_000_000,
            'messages_kept': 100_000,
            'messages_dropped': 100_000,
        }
        for key, maximum in limits.items():
            value = payload.get(key)
            if type(value) is not int or value < 0 or value > maximum:
                return None
        reason = payload.get('reason')
        if type(reason) is not str or reason not in _CONTEXT_BUDGET_REASONS:
            return None
        if status == 'ready' and reason not in {
            'trimmed_to_known_input_budget',
            'trimmed_to_application_budget_window_unknown',
            'within_known_input_budget',
            'within_application_budget_window_unknown',
            'memory_compacted', 'memory_omitted', 'auto_compacted',
        }:
            return None
        if status == 'blocked' and reason not in {
            'invalid_input', 'private_reasoning_content', 'incomplete_history',
            'estimator_error', 'invalid_estimate', 'context_anchors_too_large',
            'estimator_inconsistent',
        }:
            return None
        if status == 'deferred' and reason != 'pending_exchange':
            return None
        return dict(payload)

    def _estimate_base_instruction_tokens(self) -> int:
        if self._base_instruction_tokens_cache is not None:
            return self._base_instruction_tokens_cache
        try:
            from tools.agent_core.token_estimator import WeightedCharTokenEstimator
            from tools.workbench.prompt_builder import TOOL_SCHEMAS, build_tool_system_prompt
            est = WeightedCharTokenEstimator()
            parts = est.breakdown_request(build_tool_system_prompt('', native_tools=True), (), TOOL_SCHEMAS)
            self._base_instruction_tokens_cache = int(parts['instructions_tokens'])
        except Exception:
            self._base_instruction_tokens_cache = 2400
        return self._base_instruction_tokens_cache

    def _refresh_context_meter_preview(self) -> None:
        if not hasattr(self, 'context_meter_btn'):
            return
        try:
            from tools.agent_core.token_estimator import (
                WeightedCharTokenEstimator,
                infer_context_window_tokens,
            )
            cfg = self._current_model() or {}
            win, explicit = infer_context_window_tokens(
                str(cfg.get('model') or ''),
                cfg.get('context_window_tokens', cfg.get('max_context_tokens', 0)),
            )
            est = WeightedCharTokenEstimator()
            instr_tokens = self._estimate_base_instruction_tokens()
            conv = self._active_conversation_of(self._workspace_session or {}) if self._workspace_session else None
            msgs = list((conv or {}).get('messages') or [])
            conv_tokens = sum(est.estimate_message(m) for m in msgs if isinstance(m, dict))
            # 计入待发送的草稿与待发送视觉图片（每张图片保守 512 tokens；文件引用按需 read_file 暂不占上下文）
            draft = self.input.toPlainText().strip() if hasattr(self, 'input') else ''
            if draft:
                conv_tokens += est.estimate_text(draft)
            if self._image_attachments:
                conv_tokens += 512 * len(self._image_attachments)
            self.context_meter_btn.set_usage(ContextUsageSnapshot(
                instructions_tokens=instr_tokens,
                conversation_tokens=conv_tokens,
                context_window_tokens=win,
                calibrated=False,
                compacted=False,
                messages_dropped=0,
                window_explicit=explicit,
                status='ready',
            ))
        except Exception:
            pass

    def _clear_context_budget_state(self):
        self._context_budget_state = None
        if hasattr(self, 'context_budget_label'):
            self.context_budget_label.clear()
            self.context_budget_label.setToolTip('')
            self.context_budget_label.hide()
        self._refresh_context_meter_preview()

    def _show_context_budget_state(self, state):
        if not hasattr(self, 'context_budget_label'):
            return
        self._context_budget_state = dict(state)
        if hasattr(self, 'context_meter_btn') and state.get('schema') in (1, 3):
            from tools.agent_core.token_estimator import infer_context_window_tokens
            cfg = self._current_model() or {}
            default_win, explicit = infer_context_window_tokens(
                str(cfg.get('model') or ''),
                cfg.get('context_window_tokens', cfg.get('max_context_tokens', 0)),
            )
            win = int(state.get('context_window_tokens') or 0) or default_win
            instr = int(state.get('instructions_tokens') or 0)
            conv = int(state.get('conversation_tokens') or 0)
            if instr == 0 and conv == 0:
                est_val = int(state.get('input_estimate') or 0)
                if state.get('estimate_kind') == 'heuristic_utf8_bytes':
                    est_val = est_val // 3
                instr = min(est_val, self._estimate_base_instruction_tokens())
                conv = max(0, est_val - instr)
            self.context_meter_btn.set_usage(ContextUsageSnapshot(
                instructions_tokens=instr,
                conversation_tokens=conv,
                context_window_tokens=win,
                calibrated=bool(state.get('calibrated', False)),
                compacted=(state.get('reason') == 'auto_compacted' or int(state.get('messages_dropped') or 0) > 0),
                messages_dropped=int(state.get('messages_dropped') or 0),
                window_explicit=explicit or bool(state.get('context_window_known', False)),
                status=str(state.get('status') or 'ready'),
            ))
        zh = self.language == 'zh'
        if state.get('schema') == 2:
            short = '上下文受限 · 原文保留' if zh else 'Context limited · history kept'
            limit = state['request_byte_limit']
            tooltip = (
                f'最终序列化模型请求超过本机 JSON UTF-8 字节限额（{limit} bytes）。'
                '后续模型请求未发送；此前已完成操作仍保留记录。'
                '此本机字节限额不能保证请求符合模型上下文窗口限制。'
                if zh else
                f'The final serialized model request exceeded the local JSON UTF-8 byte ceiling ({limit} bytes). '
                'The subsequent model request was not sent; earlier completed operations remain recorded. '
                'This local byte ceiling does not guarantee the request fits within the model context window.'
            )
            self.context_budget_label.setText(short)
            self.context_budget_label.setToolTip(tooltip)
            self.context_budget_label.setAccessibleName(short)
            self.context_budget_label.show()
            return
        status = state['status']
        dropped = state['messages_dropped']
        if status == 'blocked':
            short = '上下文受限 · 原文保留' if zh else 'Context limited · history kept'
        elif status == 'deferred':
            short = '等待本轮完成 · 原文保留' if zh else 'Waiting for turn · history kept'
        elif state['reason'] == 'auto_compacted':
            short = '上下文已自动压缩 · 原文保留' if zh else 'Context auto-compacted · history kept'
        elif dropped:
            short = '请求已精简 · 原文保留' if zh else 'Request trimmed · history kept'
        else:
            # 常规状态不占用输入卡片顶部一整行显示“原文保留”
            self.context_budget_label.clear()
            self.context_budget_label.hide()
            return

        estimate = state['input_estimate']
        if state['estimate_kind'] == 'heuristic_utf8_bytes':
            estimate_detail = (
                f'本机请求大小估值：{estimate}（UTF-8 字节启发式，不是供应商 tokenizer 计量）。'
                if zh else
                f'Local request-size estimate: {estimate} (UTF-8 byte heuristic, not the provider tokenizer).'
            )
        elif state['estimate_kind'] == 'offline_weighted_tokens':
            estimate_detail = (
                f'本机离线加权 Token 估值：{estimate}（含历史 prompt_tokens 在线校准）。'
                if zh else
                f'Offline weighted token estimate: {estimate} (calibrated with prompt_tokens usage).'
            )
        else:
            estimate_detail = '本轮未产生可用估值。' if zh else 'No usable estimate was produced for this turn.'
        if zh:
            window_detail = (
                '按已配置的窗口输入额度规划；估值仍为本机近似。'
                if state['context_window_known'] else
                '服务端上下文窗口未知；本轮只能按本机输入上限近似规划，不能据此确认远端 token fit。'
            )
        else:
            window_detail = (
                'Planned against a configured window input allowance; the estimate remains local and approximate.'
                if state['context_window_known'] else
                'The server context window is unknown; this local approximate plan uses the input ceiling and cannot confirm remote token fit.'
            )
        if status == 'blocked':
            if zh:
                reason_detail = {
                    'context_anchors_too_large': '固定原文已超过本机输入上限，本轮未发送模型请求。',
                    'incomplete_history': '历史工具交换未完成或格式无效，本轮未发送模型请求。',
                    'private_reasoning_content': '历史包含私有推理字段，本轮未发送模型请求。',
                }.get(state['reason'], '规划未通过，本轮未发送模型请求。')
            else:
                reason_detail = {
                    'context_anchors_too_large': 'Pinned history exceeds the local input ceiling; no model request was sent.',
                    'incomplete_history': 'Tool history is incomplete or malformed; no model request was sent.',
                    'private_reasoning_content': 'History contains a private reasoning field; no model request was sent.',
                }.get(state['reason'], 'Planning did not pass; no model request was sent.')
        else:
            if zh:
                reason_detail = (
                    f'从本轮请求副本中移除了 {dropped} 条旧消息；完整原始对话仍保留在本机历史中。'
                    if dropped else '完整原始对话仍保留在本机历史中。'
                )
            else:
                reason_detail = (
                    f'Removed {dropped} older messages from this request copy; the complete original conversation remains in local history.'
                    if dropped else 'The complete original conversation remains in local history.'
                )
            if state['reason'] == 'auto_compacted':
                reason_detail += (' 历史或过长结果已压缩为带省略标记的节选；需要细节时会重新读取。'
                                  if zh else ' History or large results use marked excerpts; source details may need to be read again.')
        tooltip = ' '.join((estimate_detail, window_detail, reason_detail))
        self.context_budget_label.setText(short)
        self.context_budget_label.setToolTip(tooltip)
        self.context_budget_label.setAccessibleName(short)
        self.context_budget_label.show()

    def _on_space_clicked(self, item: QTreeWidgetItem, _column: int):
        """点击空间/对话节点：加载到中栏并设为 active。"""
        meta = item.data(0, Qt.ItemDataRole.UserRole) or {}
        kind = meta.get('kind')
        target_ws_id = str(meta.get('ws_id') or '')
        if self._closing or not target_ws_id or kind not in {'space', 'conversation'}:
            return
        if kind == 'conversation':
            conv_id = str(meta.get('conv_id') or '')
            ws = load_workspace(target_ws_id)
            if not ws or not conv_id:
                return
            try:
                if ws.get('active_conv_id') != conv_id and not set_active_conversation(target_ws_id, conv_id):
                    return
            except (OSError, ValueError) as exc:
                show_warning(self, self._title(), redact_error(str(exc)))
                return
        self._select_workspace(target_ws_id, select_last_conv=kind == 'conversation')

    def _active_conversation_of(self, ws: dict) -> dict | None:
        convs = ws.get('conversations') or []
        active = ws.get('active_conv_id')
        if active:
            for c in convs:
                if c.get('id') == active:
                    return c
        return convs[0] if convs else None

    def _sync_thread_title(self, ws: dict | None = None, conv: dict | None = None):
        """BUG-025: 同步顶部「工作区 / 对话」面包屑标题。"""
        if not hasattr(self, 'thread_title'):
            return
        target_ws = ws if ws is not None else (self._workspace_session or {})
        target_conv = conv if conv is not None else self._active_conversation_of(target_ws)
        ws_title = str((target_ws or {}).get('title') or '')
        conv_title = str((target_conv or {}).get('title') or '')
        self.thread_title.setText(
            ' / '.join(part for part in (ws_title, conv_title) if part)
            or ('新对话' if self.language == 'zh' else 'New chat')
        )

    def _render_conversation(self, ws: dict, conv: dict | None, *, live_skill: bool = False):
        """把某对话的消息渲染到中栏。"""
        key = (str((ws or {}).get('id') or ''), str((conv or {}).get('id') or ''))
        previous_key = getattr(self, '_rendered_conversation_key', None)
        ws_dir = str((ws or {}).get('workspace_dir') or '')
        scope = (key[0], os.path.normcase(os.path.realpath(ws_dir)) if ws_dir else '')
        old_scope = getattr(self, '_rendered_workspace_scope', None)
        if key != previous_key or scope != old_scope:
            if previous_key is not None:
                # Keep unsent text in memory only. File references never cross scopes.
                if previous_key != key or (old_scope and old_scope[1]):
                    text = self.input.toPlainText()
                    if text:
                        self._text_drafts[(old_scope, previous_key)] = text
                    self.input.setPlainText(self._text_drafts.pop((scope, key), ''))
                self._clear_attachments()
            self._select_skill(None)
        if scope != old_scope:
            self._rendered_workspace_scope = scope
            self._changes_limit = 80
            if self._changes_worker is not None:
                self._changes_worker.requestInterruption()
            self._pending_diff_select_rel = ''
            self._auto_open_changes_after_scan = False
            self._changes_scan_gen += 1
            from tools.workbench.workspace_changes import WorkspaceChangeSummary
            empty = WorkspaceChangeSummary(workspace_dir=ws_dir)
            self.changes_panel.set_loading(False)
            self.changes_panel.set_summary(empty)
            self._update_changes_header_pill(empty)
            if ws_dir:
                self._refresh_workspace_changes(force=True)
        previous_scroll = self.scroll.verticalScrollBar().value()
        follow_tail = key != previous_key or self._is_thread_at_bottom()
        self._rendered_conversation_key = key
        self._history_gen += 1
        self._history_targets.clear()
        self._history_pending.clear()
        self._scan_interrupted = False
        self._run_checkpoints.clear()
        if self._history_worker is not None:
            self._history_worker.requestInterruption()
        self._rendering_conversation = True
        self._clear_stream_preview()
        self._clear_transient_status()
        if hasattr(self, 'thread_title'):
            ws_title = str((ws or {}).get('title') or '')
            conv_title = str((conv or {}).get('title') or '')
            self.thread_title.setText(
                ' / '.join(part for part in (ws_title, conv_title) if part)
                or ('新对话' if self.language == 'zh' else 'New chat')
            )
        self._live_step_group = None
        self.scroll.clear()
        self._sync_thread_empty()
        if not conv:
            self._rendering_conversation = False
            self.input.clear()
            return
        pending = []
        pending_skill_title = ''
        turn_artifacts: list[dict] = []
        ws_dir = str((ws or {}).get('workspace_dir') or '')
        call_records = {
            (str(call.get('run_id') or ''), str(call.get('id') or '')): call
            for call in conv.get('tool_calls') or []
            if isinstance(call, dict) and call.get('id')
        }
        # The detail list is capped, but paired tool messages remain in history.
        for message in conv.get('messages') or ():
            if message.get('role') != 'tool' or not message.get('tool_run_id'):
                continue
            receipt_key = (message['tool_run_id'], message.get('tool_call_id'))
            if receipt_key in call_records:
                continue
            try:
                receipt = json.loads(message.get('content') or '')
            except (TypeError, ValueError):
                continue
            if isinstance(receipt, dict) and isinstance(receipt.get('ok'), bool):
                # Cancellation can close a message pair without a dispatched tool result.
                if receipt.get('code') in ('CANCELLED', 'NOT_STARTED'):
                    continue
                call_records[receipt_key] = {'result': receipt.get('data'), 'error': not receipt['ok']}
        call_states = {cid: ('failed' if rec.get('error') else 'ok') for cid, rec in call_records.items()}

        def record_artifact(tool_name: str, arguments: dict, call_id: tuple[str, str]) -> None:
            if tool_name not in _ARTIFACT_TOOLS:
                return
            if call_id and call_states.get(call_id) != 'ok':
                return
            rel = str(arguments.get('path') or '').strip()
            action = ''
            rec = call_records.get(call_id) if call_id else None
            if isinstance(rec, dict):
                raw_res = rec.get('result')
                parsed = None
                if isinstance(raw_res, dict):
                    parsed = raw_res
                elif isinstance(raw_res, str) and raw_res.strip().startswith('{'):
                    try:
                        parsed = json.loads(raw_res)
                    except (TypeError, ValueError):
                        parsed = None
                if isinstance(parsed, dict):
                    if parsed.get('ok') is False:
                        return
                    rel = str(parsed.get('path') or rel).strip()
                    action = str(parsed.get('action') or '').strip()
            if not rel:
                return
            rel = rel.replace('\\', '/')
            if not action:
                action = (
                    '已生成' if tool_name == 'create_ppt'
                    else ('已修改' if tool_name == 'edit_file' else '已写入')
                ) if self.language == 'zh' else (
                    'Created' if tool_name == 'create_ppt' else 'Updated'
                )
            elif self.language == 'zh' and not action.startswith('已'):
                action = f'已{action}'
            exists = bool(ws_dir and self._resolve_safe_workspace_artifact(rel, ws_dir))
            norm_key = os.path.normcase(rel)
            for idx, old in enumerate(turn_artifacts):
                if os.path.normcase(str(old.get('path') or '')) == norm_key:
                    turn_artifacts[idx] = {'path': rel, 'action': action, 'exists': exists}
                    return
            turn_artifacts.append({'path': rel, 'action': action, 'exists': exists})

        def flush_steps(*, live=False):
            nonlocal pending_skill_title
            if not pending and not pending_skill_title:
                return
            group = _StepGroup(live=live, language=self.language, skill_title=pending_skill_title)
            for kind, item in pending:
                if kind == 'note':
                    group.add_note(item)
                else:
                    group.add_step(*item)
            if live:
                self._live_step_group = group
            else:
                group.finish()
            self._insert_thread_widget(group)
            pending.clear()
            pending_skill_title = ''

        displayed_calls: set[tuple[str, str]] = set()
        for msg in conv.get('messages') or []:
            role = str(msg.get('role') or '')
            content = str(msg.get('content') or '')
            calls = (msg.get('tool_calls') or []) if role == 'assistant' else []
            if role == 'user':
                flush_steps()
                if turn_artifacts:
                    art_bubble = self._append_message(
                        'assistant',
                        '本轮已更新以下文件：' if self.language == 'zh' else 'Files updated in this turn:',
                    )
                    art_bubble.set_artifacts(list(turn_artifacts), zh=(self.language == 'zh'))
                    turn_artifacts.clear()
                if content or msg.get('attachments'):
                    self._append_message('user', content, message=msg)
                if msg.get('skill_id'):
                    pending_skill_title = msg.get('skill_title') or msg['skill_id']
                    version = str(msg.get('skill_version') or '')
                    if version:
                        label = '技能版本' if self.language == 'zh' else 'Skill version'
                        pending.append(('note', f'{label} · {version[:12]}'))
            elif role == 'assistant' and calls:
                # 调用工具前的中间说明只算过程，不当作回答展示
                if content.strip():
                    pending.append(('note', _strip_role_prefix(content)))
                for call in calls:
                    function = call.get('function') if isinstance(call, dict) else None
                    if not isinstance(function, dict):
                        continue
                    try:
                        arguments = json.loads(function.get('arguments') or '{}')
                    except (TypeError, ValueError):
                        arguments = {}
                    cid = (msg.get('tool_run_id') or '', str(call.get('id') or ''))
                    # Provider IDs are only unique inside a run. Preserve unscoped legacy rows.
                    if cid[0] and cid[1]:
                        if cid in displayed_calls:
                            continue
                        displayed_calls.add(cid)
                    state = call_states.get(cid, 'recorded')
                    tool_name = str(function.get('name') or '')
                    pending.append(('step', (tool_name, arguments, state)))
                    record_artifact(tool_name, arguments if isinstance(arguments, dict) else {}, cid)
            elif role == 'assistant' and content:
                flush_steps()
                reason = self._failure_messages.get(str(msg.get('id') or ''))
                if msg.get('verification_failed'):
                    bubble = self._append_message('assistant', content, message=msg, status='failed')
                elif reason:
                    bubble = self._append_message('assistant', empty_answer_text(reason, self.language),
                                                  message=msg, status='failed')
                else:
                    if content.strip() == 'Agent 执行失败（MODEL_FAILED:MalformedToolCallError）。':
                        content = ('工具参数未能解析，失败原因和步骤数未知。\n\n'
                                   '技术详情：MODEL_FAILED:MalformedToolCallError') if self.language == 'zh' else (
                                       'Tool arguments could not be parsed. Cause and step count are unknown.\n\n'
                                       'Details: MODEL_FAILED:MalformedToolCallError')
                    bubble = self._append_message('assistant', content, message=msg)
                    if msg.get('perf_stats'):
                        bubble.set_perf_stats(msg.get('perf_stats'), zh=(self.language == 'zh'), live=False)
                cp_run_id = str(msg.get('checkpoint_run_id') or '').strip()
                if turn_artifacts:
                    bubble.set_artifacts(turn_artifacts, zh=(self.language == 'zh'))
                if cp_run_id and ws_dir:
                    self._history_pending[cp_run_id] = (bubble, turn_artifacts, True)
                turn_artifacts = []
        flush_steps(live=live_skill)
        if turn_artifacts:
            art_bubble = self._append_message(
                'assistant',
                '本轮已更新以下文件：' if self.language == 'zh' else 'Files updated in this turn:',
            )
            art_bubble.set_artifacts(list(turn_artifacts), zh=(self.language == 'zh'))
            turn_artifacts.clear()
        if ws_dir and os.path.isdir(ws_dir):
            self._scan_interrupted = True
            self._start_checkpoint_scan(ws_dir)
        self._rendering_conversation = False
        if self._context_budget_state is None:
            self._refresh_context_meter_preview()
        if follow_tail:
            self._scroll_to_bottom()
        else:
            self.scroll.restore_scroll(previous_scroll)

    def _on_space_tree_menu(self, pos):
        item = self.space_tree.itemAt(pos)
        if item is None:
            return
        meta = item.data(0, Qt.ItemDataRole.UserRole) or {}
        kind = meta.get('kind')
        ws_id = str(meta.get('ws_id') or '')
        zh = self.language == 'zh'
        menu = QMenu(self.space_tree)
        if kind == 'space':
            menu.addAction('新建对话' if zh else 'New conversation', lambda: self._new_conversation_for_ws(ws_id))
            menu.addAction('重命名工作区' if zh else 'Rename workspace', lambda: self._rename_workspace(ws_id))
            menu.addAction('更换目录' if zh else 'Change directory', lambda: self._change_workspace_dir(ws_id))
            menu.addSeparator()
            menu.addAction('删除工作区' if zh else 'Delete workspace', lambda: self._delete_workspace(ws_id))
        elif kind == 'conversation':
            conv_id = str(meta.get('conv_id') or '')
            menu.addAction('新建对话' if zh else 'New conversation', lambda: self._new_conversation_for_ws(ws_id))
            menu.addAction('重命名对话' if zh else 'Rename conversation', lambda: self._rename_conversation(ws_id, conv_id))
            menu.addSeparator()
            menu.addAction('删除对话' if zh else 'Delete conversation', lambda: self._delete_conversation(ws_id, conv_id))
        menu.exec(self.space_tree.viewport().mapToGlobal(pos))

    def _new_conversation_for_ws(self, ws_id: str):
        zh = self.language == 'zh'
        title, ok = QInputDialog.getText(self, '新建对话' if zh else 'New conversation', '对话名称：' if zh else 'Title:')
        if not ok or not title.strip():
            return
        task = self._active_task
        if task and task.get('workspace_id') == str(ws_id):
            self._invalidate_active_task('new conversation')
        ws, conv_id = create_conversation(ws_id, title.strip())
        if not ws:
            return
        if self._workspace_session and self._workspace_session.get('id') == ws_id:
            self._workspace_session = ws
            self._tool_calls = []
            self._render_conversation(ws, self._active_conversation_of(ws))
        self._refresh_space_tree(select_ws_id=ws_id, select_conv_id=conv_id)

    def _rename_workspace(self, ws_id: str):
        ws = load_workspace(ws_id)
        if not ws:
            return
        zh = self.language == 'zh'
        title, ok = QInputDialog.getText(
            self, '重命名工作区' if zh else 'Rename workspace',
            '工作区名称：' if zh else 'Workspace title:',
            text=str(ws.get('title') or ''),
        )
        if not ok or not title.strip():
            return
        updated = update_workspace(ws_id, {'title': title.strip()})
        if updated and self._workspace_session and self._workspace_session.get('id') == ws_id:
            self._workspace_session = updated
            self._sync_thread_title()
        self._refresh_space_tree(select_ws_id=ws_id)

    def _change_workspace_dir(self, ws_id: str):
        zh = self.language == 'zh'
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        from ui.file_dialog import get_existing_directory
        start = get_dialog_start_dir('agent_workspace', os.path.expanduser('~'))
        path = get_existing_directory(
            self,
            '更换工作目录' if zh else 'Change directory',
            start,
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('agent_workspace', path, is_directory=True)
        current = self._workspace_session or {}
        if current.get('id') == ws_id and os.path.realpath(str(current.get('workspace_dir') or '')) != os.path.realpath(path):
            self._invalidate_active_task('workspace directory changed')
            self._clear_attachments()
        updated = update_workspace(ws_id, {'workspace_dir': path})
        if updated and self._workspace_session and self._workspace_session.get('id') == ws_id:
            self._workspace_session = updated
            self._set_workspace_dir_label(path)
            self._refresh_tree(path)
            self._render_conversation(updated, self._active_conversation_of(updated))
        self._refresh_space_tree(select_ws_id=ws_id)

    def _delete_workspace(self, ws_id: str):
        ws = load_workspace(ws_id)
        if not ws:
            return
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '删除工作区' if zh else 'Delete workspace',
            f'确定要删除工作区「{ws.get("title") or "未命名"}」及其所有对话吗？' if zh else 'Delete this workspace and all conversations?',
            danger=True,
        ):
            return
        task = self._active_task
        if task and task.get('workspace_id') == str(ws_id):
            self._invalidate_active_task('workspace deleted')
        delete_workspace(ws_id)
        if self._workspace_session and self._workspace_session.get('id') == ws_id:
            metas = list_workspaces()
            if metas:
                self._select_workspace(str(metas[0].get('id') or ''), select_last_conv=True)
            else:
                self._workspace_session = None
                self.project_tree.clear()
                self._render_conversation({}, None)
                self._set_workspace_dir_label('')
        self._text_drafts = {k: v for k, v in self._text_drafts.items() if k[1][0] != ws_id}
        self._refresh_space_tree()

    def _rename_conversation(self, ws_id: str, conv_id: str):
        ws = load_workspace(ws_id)
        if not ws:
            return
        conv = None
        for c in ws.get('conversations') or []:
            if c.get('id') == conv_id:
                conv = c
                break
        cur_title = str((conv or {}).get('title') or '')
        zh = self.language == 'zh'
        title, ok = QInputDialog.getText(
            self, '重命名对话' if zh else 'Rename conversation',
            '对话名称：' if zh else 'Conversation title:',
            text=cur_title,
        )
        if not ok or not title.strip():
            return
        updated = rename_conversation(ws_id, conv_id, title.strip())
        if updated and self._workspace_session and self._workspace_session.get('id') == ws_id:
            self._workspace_session = updated
            self._sync_thread_title()
        self._refresh_space_tree(select_ws_id=ws_id, select_conv_id=conv_id)

    def _delete_conversation(self, ws_id: str, conv_id: str):
        ws = load_workspace(ws_id)
        if not ws:
            return
        conv = None
        for c in ws.get('conversations') or []:
            if c.get('id') == conv_id:
                conv = c
                break
        cur_title = str((conv or {}).get('title') or '当前对话')
        zh = self.language == 'zh'
        if not confirm_action(
            self,
            '删除对话' if zh else 'Delete conversation',
            f'确定要删除对话「{cur_title}」吗？' if zh else 'Delete this conversation?',
            danger=True,
        ):
            return
        task = self._active_task
        if task and task.get('workspace_id') == str(ws_id) and task.get('conversation_id') == str(conv_id):
            self._invalidate_active_task('conversation deleted')
        delete_conversation(ws_id, conv_id)
        updated = load_workspace(ws_id)
        if updated and self._workspace_session and self._workspace_session.get('id') == ws_id:
            self._workspace_session = updated
            active_c = self._active_conversation_of(updated)
            self._render_conversation(updated, active_c)
        self._refresh_space_tree(select_ws_id=ws_id)

    def _pick_workspace_file_ref(self):
        ws_dir = self._workspace_session.get('workspace_dir') if self._workspace_session else ''
        zh = self.language == 'zh'
        if not ws_dir or not os.path.isdir(ws_dir):
            show_warning(self, '请先绑定工作目录' if zh else 'Bind workspace first', '当前工作区尚未绑定有效工作文件夹。')
            return
        from tools.dialog_paths import remember_dialog_path
        from ui.file_dialog import get_open_file_names
        paths, _ = get_open_file_names(
            self,
            '选择工作区内文件' if zh else 'Pick workspace file',
            ws_dir,
            '所有文件 (*.*)' if zh else 'All Files (*)',
            language=self.language,
        )
        if not paths:
            return
        remember_dialog_path('agent_file_ref', paths[0])
        self._add_workspace_file_refs(paths)

    def _add_workspace_file_refs(self, paths: list[str]) -> bool:
        ws_dir = self._workspace_session.get('workspace_dir') if self._workspace_session else ''
        zh = self.language == 'zh'
        if not ws_dir or not os.path.isdir(ws_dir):
            show_warning(
                self,
                '请先绑定工作目录' if zh else 'Bind workspace first',
                '当前工作区尚未绑定有效工作文件夹，无法引用代码文件。' if zh else 'Bind a valid workspace folder first.',
            )
            return False
        added = False
        for p in paths:
            if not self._is_path_within_workspace(p, ws_dir):
                show_warning(self, '禁止引用工作区外文件', f'文件「{os.path.basename(p)}」超出当前绑定的工作区范围，已拒绝。')
                continue
            rel = os.path.relpath(os.path.realpath(p), os.path.realpath(ws_dir)).replace('\\', '/')
            if rel not in self._file_attachments:
                self._file_attachments.append(rel)
                added = True
        if added:
            self._refresh_attachment_bar()
        return added

    def _resolve_agent_image_entry(self, entry: str, ws_dir: str = '') -> tuple[str, str, bool]:
        """解析 Agent 图片附件条目，返回 (full_path, display_label, inside_workspace)。"""
        text = str(entry or '').strip()
        if not text:
            return '', '', False
        if os.path.isabs(text):
            full = os.path.normpath(text)
            inside = bool(ws_dir and os.path.isdir(ws_dir) and self._is_path_within_workspace(full, ws_dir))
            if inside:
                label = os.path.relpath(os.path.realpath(full), os.path.realpath(ws_dir)).replace('\\', '/')
            else:
                label = os.path.basename(full)
            return full, label, inside
        full = os.path.normpath(os.path.join(ws_dir, text)) if ws_dir else text
        return full, text, True

    def _current_image_total_bytes(self, ws_dir: str = '') -> int:
        total = 0
        for entry in self._image_attachments:
            full_p, _label, _inside = self._resolve_agent_image_entry(entry, ws_dir)
            if full_p and os.path.isfile(full_p):
                try:
                    total += os.path.getsize(full_p)
                except OSError:
                    pass
        return total

    def _add_image_paths(self, paths: list[str]) -> bool:
        ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '')
        zh = self.language == 'zh'
        max_mb = MAX_VISION_ATTACHMENT_BYTES // (1024 * 1024)
        max_total_mb = MAX_VISION_TOTAL_BYTES // (1024 * 1024)
        existing_keys: set[str] = set()
        for entry in self._image_attachments:
            full_p, _lbl, _in_ws = self._resolve_agent_image_entry(entry, ws_dir)
            if full_p:
                existing_keys.add(os.path.normcase(os.path.realpath(full_p)))
        total_bytes = self._current_image_total_bytes(ws_dir)
        added = False
        for raw_p in paths:
            ok_img, resolved, inside_ws, err_img = resolve_vision_image_path(raw_p, ws_dir)
            name = os.path.basename(str(raw_p or '')) or str(raw_p or '')
            if not ok_img:
                show_warning(
                    self,
                    '无法添加图片' if zh else 'Cannot attach image',
                    f'图片「{name}」{err_img}。' if zh else f'Image "{name}": {err_img}',
                )
                continue
            key = os.path.normcase(os.path.realpath(resolved))
            if key in existing_keys:
                continue
            if len(self._image_attachments) >= MAX_VISION_ATTACHMENTS_PER_TURN:
                show_warning(
                    self,
                    '图片数量已达上限' if zh else 'Image limit reached',
                    f'单轮最多附带 {MAX_VISION_ATTACHMENTS_PER_TURN} 张图片。'
                    if zh else f'Up to {MAX_VISION_ATTACHMENTS_PER_TURN} images per turn.',
                )
                break
            try:
                size = os.path.getsize(resolved)
                with open(resolved, 'rb') as fh:
                    header = fh.read(16)
            except OSError:
                continue
            if size <= 0 or size > MAX_VISION_ATTACHMENT_BYTES:
                show_warning(
                    self,
                    '图片体积超限' if zh else 'Image too large',
                    f'图片「{name}」超过单张 {max_mb} MB 上限，已跳过。'
                    if zh else f'Image "{name}" exceeds the {max_mb} MB limit.',
                )
                continue
            if not has_valid_image_signature(header):
                show_warning(
                    self,
                    '图片格式无效' if zh else 'Invalid image file',
                    f'文件「{name}」不是有效的 PNG/JPG/WebP/GIF/BMP 图片，已跳过。'
                    if zh else f'File "{name}" is not a valid PNG/JPG/WebP/GIF/BMP image.',
                )
                continue
            if total_bytes + size > MAX_VISION_TOTAL_BYTES:
                show_warning(
                    self,
                    '单轮图片总大小超限' if zh else 'Total image size limit',
                    f'单轮图片总大小不能超过 {max_total_mb} MB，已跳过「{name}」。'
                    if zh else f'Total images per turn cannot exceed {max_total_mb} MB; skipped "{name}".',
                )
                continue
            if inside_ws and ws_dir and os.path.isdir(ws_dir):
                stored = os.path.relpath(resolved, os.path.realpath(ws_dir)).replace('\\', '/')
            else:
                stored = resolved
            self._image_attachments.append(stored)
            existing_keys.add(key)
            total_bytes += size
            added = True
        if added:
            self._refresh_attachment_bar()
        return added

    def _on_images_pasted(self, images: list):
        if self._closing or self._agent_worker is not None or self._vision_worker is not None:
            return
        zh = self.language == 'zh'
        if len(self._image_attachments) >= MAX_VISION_ATTACHMENTS_PER_TURN:
            show_warning(
                self,
                '图片数量已达上限' if zh else 'Image limit reached',
                f'单轮最多附带 {MAX_VISION_ATTACHMENTS_PER_TURN} 张图片。'
                if zh else f'Up to {MAX_VISION_ATTACHMENTS_PER_TURN} images per turn.',
            )
            return
        remaining = MAX_VISION_ATTACHMENTS_PER_TURN - len(self._image_attachments)
        if images:
            scope = (getattr(self, '_rendered_workspace_scope', None), getattr(self, '_rendered_conversation_key', None))
            self._start_vision_worker(_PasteWorker(images[:remaining]), scope)

    def _finish_paste(self, saved_images: list, scope):
        zh = self.language == 'zh'
        for saved in saved_images:
            current = (getattr(self, '_rendered_workspace_scope', None), getattr(self, '_rendered_conversation_key', None))
            accept = not self._closing and scope == current
            if not saved.get('ok'):
                if accept:
                    show_warning(self, '粘贴截图失败' if zh else 'Paste screenshot failed', str(saved.get('error') or ''))
                continue
            saved_path = str(saved.get('path') or '')
            if saved_path and (not accept or not self._add_image_paths([saved_path])):
                try:
                    os.remove(saved_path)
                except OSError:
                    pass

    def _on_files_dropped(self, paths: list):
        if self._closing or self._agent_worker is not None or self._vision_worker is not None:
            return
        img_paths = [p for p in paths if os.path.splitext(p)[1].lower() in IMAGE_EXTENSIONS]
        other_paths = [p for p in paths if os.path.splitext(p)[1].lower() not in IMAGE_EXTENSIONS]
        if img_paths:
            self._add_image_paths(img_paths)
        if other_paths:
            self._add_workspace_file_refs(other_paths)

    def _pick_workspace_image_ref(self):
        ws_dir = self._workspace_session.get('workspace_dir') if self._workspace_session else ''
        zh = self.language == 'zh'
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        from ui.file_dialog import get_open_file_names
        start_dir = get_dialog_start_dir('agent_image_ref', fallback=ws_dir or '')
        paths, _ = get_open_file_names(
            self,
            '选择图片（支持任意本地目录，最多 4 张 · 单张 ≤3MB）' if zh else 'Pick images (max 4, ≤3MB each)',
            start_dir,
            '图片文件 (*.png *.jpg *.jpeg *.webp *.gif *.bmp)' if zh else 'Images (*.png *.jpg *.jpeg *.webp *.gif *.bmp)',
            language=self.language,
        )
        if not paths:
            return
        remember_dialog_path('agent_image_ref', paths[0])
        self._add_image_paths(paths)

    def _on_composer_draft_changed(self):
        if self._context_budget_state is None:
            self._refresh_context_meter_preview()

    def _remove_attachment(self, kind: str, index: int):
        if kind == 'image' and 0 <= index < len(self._image_attachments):
            self._image_attachments.pop(index)
        elif kind == 'file' and 0 <= index < len(self._file_attachments):
            self._file_attachments.pop(index)
        self._refresh_attachment_bar()

    def _clear_attachments(self):
        if self._vision_worker is not None:
            self._stop()
        self._file_attachments.clear()
        self._image_attachments.clear()
        self._refresh_attachment_bar()

    def _refresh_attachment_bar(self):
        ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '')
        zh = self.language == 'zh'
        file_cards = [
            {
                'kind': 'file',
                'name': os.path.basename(rel),
                'rel': rel,
                'path': os.path.normpath(os.path.join(ws_dir, rel)) if ws_dir else '',
                'badge': '按需读取' if zh else 'On-demand',
            }
            for rel in self._file_attachments
        ]
        img_cards = []
        img_labels = []
        for entry in self._image_attachments:
            full_p, display_lbl, inside_ws = self._resolve_agent_image_entry(entry, ws_dir)
            sz = 0
            if full_p and os.path.isfile(full_p):
                try:
                    sz = os.path.getsize(full_p)
                except OSError:
                    sz = 0
            card = {
                'kind': 'image',
                'name': os.path.basename(full_p or display_lbl),
                'path': full_p,
                'size': sz,
                'est_tokens': 512,
            }
            if inside_ws:
                card['rel'] = display_lbl
            img_cards.append(card)
            img_labels.append(display_lbl)
        if hasattr(self, 'attachment_strip'):
            self.attachment_strip.set_attachments(file_cards, img_cards, workspace_dir=ws_dir)
        parts = [f'📎 {f}' for f in self._file_attachments] + [f'🖼 {img}' for img in img_labels]
        if parts:
            prefix = '已附加引用：' if zh else 'Attached: '
            self.attachment_bar.setText(prefix + ' · '.join(parts))
        else:
            self.attachment_bar.setText('')
        self.attachment_bar.hide()
        if self._context_budget_state is None:
            self._refresh_context_meter_preview()

    def _new_conversation(self):
        """在当前空间下新建一个对话。"""
        if not self._workspace_session:
            self._new_workspace()
            return
        self._new_conversation_for_ws(self._workspace_session.get('id'))

    def _new_workspace(self):
        """新建工作台（空间）。"""
        title, ok = QInputDialog.getText(self, '新建工作台', '工作台名称：')
        if not ok or not title.strip():
            return
        ws = empty_workspace(title=title.strip())
        try:
            save_workspace(ws)
        except (OSError, ValueError) as exc:
            show_warning(self, self._title(), redact_error(str(exc)))
            return
        self._invalidate_active_task('workspace changed')
        self._clear_attachments()
        self._workspace_session = ws
        self._tool_calls = []
        self._plan_confirm = False if self._intranet_plan_skip() else bool(ws.get('plan_confirm'))
        self.exec_mode_combo.blockSignals(True)
        self.exec_mode_combo.setCurrentIndex(1 if self._plan_confirm else 0)
        self.exec_mode_combo.blockSignals(False)
        self._update_exec_mode_tooltips()
        self._set_workspace_dir_label('')
        self.project_tree.clear()
        self._render_conversation(ws, self._active_conversation_of(ws))
        self._append_message('assistant',
            f'工作台「{title}」已就绪。请先绑定工作文件夹，然后描述你的任务。')
        self._refresh_space_tree(select_ws_id=ws.get('id'))

    # ── 发送 / Agent 执行 ─────────────────────────────────────────────────

    def _sync_running_state(self):
        zh = self.language == 'zh'
        preparing = self._vision_worker is not None
        is_running = self._agent_worker is not None or preparing
        if is_running:
            self.send_btn.setText('停止' if zh else 'Stop')
            apply_button(self.send_btn, 'secondary', compact=True)
            stopping = self._pending_vision is None if preparing else (self._active_task or {}).get('stop_requested')
            self.send_btn.setEnabled(not self._closing and not stopping)
        else:
            self.send_btn.setText('发送' if zh else 'Send')
            apply_button(self.send_btn, 'primary', compact=True)
            self.send_btn.setEnabled(not self._closing)
        self.send_btn.setMinimumWidth(self.send_btn.sizeHint().width())
        self.retry_save_btn.setEnabled(not is_running and not self._closing)
        self.model_combo.setEnabled(not is_running and not self._closing)
        if hasattr(self, 'model_pill'):
            self.model_pill.setEnabled(not is_running and not self._closing)
        self.exec_mode_combo.setEnabled(not is_running and not self._closing)
        self.exec_mode_pill.setEnabled(not is_running and not self._closing)
        self.input.setEnabled(not self._closing and not preparing)
        self.attachment_strip.setEnabled(not preparing)
        self.skill_chip.setEnabled(not preparing)
        self.add_attachment_btn.setEnabled(not is_running and not self._closing)

    def _on_action_clicked(self):
        if self._agent_worker is not None or self._vision_worker is not None:
            self._stop()
        else:
            self._send()

    def _select_skill(self, item: dict | None):
        self._selected_skill = item
        if item is not None:
            self.skill_chip.setText(f"{item['title']}  ×")
            self.skill_chip.setToolTip('移除所选技能' if self.language == 'zh' else 'Remove selected skill')
        self.skill_chip.setVisible(item is not None)

    def _reload_skill_menu(self):
        self.skill_menu.clear()
        try:
            skills = harness_project.list_tasks(scope='agent_workbench', strict=True)
        except harness_project.SkillManifestError:
            warning = '无法读取技能清单' if self.language == 'zh' else 'Could not read the skill manifest'
            self.skill_menu.addAction(warning).setEnabled(False)
            skills = []
        for item in skills:
            if item['enabled']:
                self.skill_menu.addAction(item['title'], lambda checked=False, skill=item: self._select_skill(skill))
        if self.skill_menu.actions():
            self.skill_menu.addSeparator()
        label = '管理 / 导入技能…' if self.language == 'zh' else 'Manage / import skills…'
        self.skill_menu.addAction(label, self._open_skill_manager)

    def _open_skill_manager(self):
        from ui.skill_manager_dialog import SkillManagerDialog
        SkillManagerDialog(self, language=self.language).exec()

    def _start_vision_worker(self, worker, snapshot):
        self._vision_worker = worker
        self._pending_vision = snapshot
        worker.finished.connect(self._on_vision_finished, Qt.ConnectionType.QueuedConnection)
        self._sync_running_state()
        self._set_transient_status('正在处理图片…' if self.language == 'zh' else 'Preparing images…')
        worker.start()

    def _on_vision_finished(self):
        worker = self.sender()
        if self._vision_worker is not worker:
            return
        snapshot = self._pending_vision
        self._vision_worker = self._pending_vision = None
        self._clear_transient_status()
        self._sync_running_state()
        if isinstance(worker, _PasteWorker):
            saved_images = worker.saved
            worker.deleteLater()
            self._finish_paste(saved_images, snapshot)
            self._finish_shutdown_if_idle()
            return
        urls = worker.urls
        worker.deleteLater()
        if self._closing or snapshot is None:
            self._finish_shutdown_if_idle()
            return
        if not urls:
            show_warning(self, self._title(), '图片不可用或请求过大，请检查附件或缩短内容后重试。'
                         if self.language == 'zh' else 'Images unavailable or over budget. Check attachments or shorten the message.')
            return
        # Revalidate the same submission before acquiring the gate or touching history.
        self._send(prepared=(snapshot, urls))

    def _send(self, *, prepared=None):
        """工作台发送：先校验并准备附件，再启动 ReAct 循环。"""
        if self._closing or self._agent_worker is not None or self._vision_worker is not None:
            return
        workspace_id = (self._workspace_session or {}).get('id')
        if any(item['session_id'] == workspace_id for item, _ in self._pending_saves.values()):
            show_warning(self, self._title(), '上轮结果尚未保存，请先点击“重试保存”。'
                         if self.language == 'zh' else 'Retry saving the previous result before sending.')
            return
        user_text = self.input.toPlainText().strip()
        if not user_text and not self._file_attachments and not self._image_attachments:
            return
        model_cfg = dict(self._current_model() or {})
        if not model_cfg.get('enabled') or not model_cfg.get('base_url'):
            self.refresh_llm_health_banner()
            return
        if model_cfg.get('provider') == 'deepseek' and not str(model_cfg.get('token') or '').strip():
            show_warning(self, self._title(), '请先在模型设置中填写并保存 DeepSeek API Key。草稿和附件已保留。'
                         if self.language == 'zh' else 'Save a DeepSeek API key in model settings first. Your draft and attachments are unchanged.')
            return
        if self._image_attachments and not model_cfg.get('supports_vision'):
            show_warning(self, self._title(), '请切换到支持视觉的模型，或移除图片后再发送。'
                         if self.language == 'zh' else 'Select a vision model or remove the images.')
            return
        if not self._workspace_session:
            self._new_workspace()
            if user_text and not self.input.toPlainText():
                self.input.setPlainText(user_text)
        ws = self._workspace_session
        if not ws:
            return
        ws_dir = str(ws.get('workspace_dir') or '')
        if not ws_dir or not os.path.isdir(ws_dir):
            self._append_message('assistant', '请先绑定工作文件夹，再发起任务。' if self.language == 'zh' else 'Bind a workspace folder before starting a task.')
            return
        skill_snapshot = None
        if self._selected_skill is not None:
            try:
                skill_snapshot = harness_project.load_workbench_skill(self._selected_skill['task'], model_cfg)
            except ValueError as exc:
                show_warning(self, self._title(), str(exc))
                return

        attachments = list(self._file_attachments)
        valid_attachments = []
        for rel in attachments:
            ok, resolved, _error = self._validate_workspace_relative_path(rel, ws_dir)
            if ok and os.path.isfile(resolved):
                valid_attachments.append(rel)
        image_attachments = list(self._image_attachments)
        valid_images = []
        valid_image_records = []
        total_vision_bytes = 0
        for entry in image_attachments[:MAX_VISION_ATTACHMENTS_PER_TURN]:
            ok_img, resolved_img, inside_ws, _err_img = resolve_vision_image_path(entry, ws_dir)
            if not ok_img:
                continue
            try:
                image_stat = os.stat(resolved_img)
                img_size = image_stat.st_size
            except OSError:
                continue
            if img_size <= 0 or img_size > MAX_VISION_ATTACHMENT_BYTES:
                continue
            if total_vision_bytes + img_size > MAX_VISION_TOTAL_BYTES:
                continue
            total_vision_bytes += img_size
            valid_images.append(entry)
            rel_label = (
                os.path.relpath(resolved_img, os.path.realpath(ws_dir)).replace('\\', '/')
                if inside_ws and ws_dir and os.path.isdir(ws_dir) else ''
            )
            valid_image_records.append({
                'entry': entry,
                'path': resolved_img,
                'name': os.path.basename(resolved_img),
                'rel': rel_label,
                'inside_ws': inside_ws,
                'size': img_size,
                'stamp': (image_stat.st_mtime_ns, image_stat.st_ino),
            })
        if len(valid_attachments) != len(attachments) or len(valid_images) != len(image_attachments):
            show_warning(self, self._title(), '部分附件已失效或超过限制，请移除或重新选择后再发送。'
                         if self.language == 'zh' else 'Remove or replace unavailable or oversized attachments.')
            return
        extra_blocks = []
        if valid_attachments:
            if self.language == 'zh':
                refs_context = (
                    '以下是绑定工作区内的文件路径引用，目前尚未读取文件内容。请先对每个引用调用 read_file 工具获取内容，'
                    '再基于实际读取结果回答；不要声称已读取未成功读取的文件。\n' +
                    '\n'.join(f'- `{rel}`' for rel in valid_attachments)
                )
            else:
                refs_context = (
                    'The following are file path references inside the bound workspace; their contents have not been read yet. '
                    'Call the read_file tool for each reference before answering, and only claim successful reads returned by the tool.\n' +
                    '\n'.join(f'- `{rel}`' for rel in valid_attachments)
                )
            extra_blocks.append(refs_context)
        if valid_image_records:
            ws_img_lines = [f"- 🖼 `{rec['rel']}`" for rec in valid_image_records if rec['inside_ws'] and rec['rel']]
            ext_img_lines = [f"- 🖼 {rec['name']}" for rec in valid_image_records if not (rec['inside_ws'] and rec['rel'])]
            if self.language == 'zh':
                lines = []
                if ws_img_lines:
                    lines.append(
                        '以下是本次附带的工作区图片（已随本条消息以多模态视觉块传入；如当前模型不支持视觉，也可调用 read_image 检查尺寸与格式）：\n'
                        + '\n'.join(ws_img_lines)
                    )
                if ext_img_lines:
                    lines.append(
                        '以下是本次附带的本地截图/参考图片（已随本条消息以多模态视觉块传入，不在代码工作区内）：\n'
                        + '\n'.join(ext_img_lines)
                    )
                img_context = '\n\n'.join(lines)
            else:
                lines = []
                if ws_img_lines:
                    lines.append(
                        'Attached workspace images (sent as multimodal vision blocks with this turn; call read_image to inspect metadata if needed):\n'
                        + '\n'.join(ws_img_lines)
                    )
                if ext_img_lines:
                    lines.append(
                        'Attached local images (sent as multimodal vision blocks with this turn; outside the bound workspace):\n'
                        + '\n'.join(ext_img_lines)
                    )
                img_context = '\n\n'.join(lines)
            extra_blocks.append(img_context)
        if extra_blocks:
            joined_extra = '\n\n'.join(extra_blocks)
            text = f'{user_text}\n\n{joined_extra}' if user_text else joined_extra
        else:
            text = user_text
        conv = self._active_conversation_of(ws)
        if conv is None:
            self._append_message('assistant', '请先新建对话。' if self.language == 'zh' else 'Create a conversation before starting a task.')
            return
        import copy
        from tools.agent_core import CancellationToken
        from tools.workbench import ShadowCheckpointManager

        prepared_image_urls = []
        if valid_image_records or prepared is not None:
            snapshot = (
                ws['id'], conv['id'], os.path.realpath(ws_dir), ws.get('workspace_revision'),
                conv.get('conversation_revision'), self._plan_confirm, model_cfg, text,
                getattr(skill_snapshot, 'id', None), getattr(skill_snapshot, 'version_hash', None),
                valid_attachments, valid_image_records,
            )
            if prepared is None:
                worker = _VisionWorker([rec['path'] for rec in valid_image_records], len(text.encode('utf-8')))
                self._start_vision_worker(worker, snapshot)
                return
            previous, prepared_image_urls = prepared
            if previous != snapshot or len(prepared_image_urls) != len(valid_image_records):
                show_warning(self, self._title(), '发送内容或配置已变化，请确认后重新发送。'
                             if self.language == 'zh' else 'The message or settings changed. Review and resend.')
                return

        task_id = uuid.uuid4().hex
        if not GLOBAL_WORKSPACE_GATE.try_acquire(ws_dir, task_id):
            show_warning(
                self,
                self._title(),
                '该工作区目录已有运行中的 Agent 任务或撤回操作，请等待结束后再发起新任务。'
                if self.language == 'zh'
                else 'Another Agent task or rollback is already active on this workspace directory.',
            )
            return

        prev_messages = copy.deepcopy(conv.get('messages') or [])
        prev_tool_calls = copy.deepcopy(conv.get('tool_calls') or [])
        worker_started = False
        checkpoint = None
        try:
            messages = list(prev_messages)
            tool_calls = list(prev_tool_calls)
            user_message = {'id': 'wb-user-' + uuid.uuid4().hex, 'role': 'user', 'content': text}
            if valid_attachments or valid_images:
                zh_now = self.language == 'zh'
                msg_atts = []
                for rec in valid_image_records:
                    att_item = {
                        'kind': 'image',
                        'name': rec['name'],
                        'path': rec['path'],
                        'size': rec['size'],
                        'est_tokens': 512,
                    }
                    if rec['inside_ws'] and rec['rel']:
                        att_item['rel'] = rec['rel']
                    msg_atts.append(att_item)
                for rel in valid_attachments:
                    full_p = os.path.normpath(os.path.join(ws_dir, rel))
                    msg_atts.append({
                        'kind': 'file',
                        'name': os.path.basename(rel),
                        'rel': rel,
                        'path': full_p,
                        'badge': '按需读取' if zh_now else 'On-demand',
                    })
                user_message['attachments'] = msg_atts
                user_message['display_content'] = user_text
            if skill_snapshot is not None:
                user_message.update(skill_id=skill_snapshot.id, skill_title=skill_snapshot.title,
                                    skill_version=skill_snapshot.version_hash)
            messages.append(user_message)
            conv['messages'] = messages
            conv['tool_calls'] = tool_calls
            save_workspace(ws)
            # The existing thread is already rendered. Replaying every historical
            # checkpoint on each send would block the GUI before the worker starts.
            if prev_messages and getattr(self, '_rendered_conversation_key', None) == (ws['id'], conv['id']):
                self._clear_stream_preview()
                self._clear_transient_status()
                self._live_step_group = None
                self._append_message('user', text, message=user_message)
                if skill_snapshot is not None:
                    group = _StepGroup(live=True, language=self.language, skill_title=skill_snapshot.title)
                    label = '技能版本' if self.language == 'zh' else 'Skill version'
                    group.add_note(f'{label} · {skill_snapshot.version_hash[:12]}')
                    self._live_step_group = group
                    self._insert_thread_widget(group)
            else:
                self._render_conversation(ws, conv, live_skill=skill_snapshot is not None)
            self._scroll_to_bottom()

            checkpoint = ShadowCheckpointManager(
                task_id, workspace_dir=ws_dir, workbench_origin=(ws['id'], conv['id'], user_message['id']),
            )
            from tools.agent_diag import log_agent_event
            log_agent_event('wb_send', task=task_id,
                            capability=model_cfg.get('agent_capability'),
                            deadline_seconds=model_cfg.get('agent_deadline_seconds'))
            cancellation = CancellationToken()
            workspace_id = str(ws.get('id') or '')
            conversation_id = str(conv.get('id') or '')
            profile_id = str(model_cfg.get('id') or '')
            model_adapter = self._build_model_adapter_for_task(model_cfg)
            from tools.agent_core.memory import MemoryBinding
            from tools.agent_core.memory_context import model_profile_revision
            memory_binding = MemoryBinding(
                workspace_id, conversation_id, ws['workspace_revision'],
                conv['conversation_revision'], model_profile_revision(model_cfg),
            )
            self._active_task = {
                'id': task_id,
                'workspace_id': workspace_id,
                'conversation_id': conversation_id,
                'workspace_dir': os.path.realpath(ws_dir),
                'profile_id': profile_id,
                'workspace_revision': ws['workspace_revision'],
                'conversation_revision': conv['conversation_revision'],
                'base_message_count': len(messages),
                'base_tool_call_count': len(tool_calls),
                'user_message_id': user_message['id'],
                'cancellation': cancellation,
                'checkpoint': checkpoint,
                'invalidated': False,
            }
            self._clear_context_budget_state()
            if self._bridge is None:
                self._bridge = _WorkbenchBridge(self)
            bridge = self._bridge
            approval_policy = _BridgeApprovalPolicy(bridge, task_id)
            confirm_cb = lambda title, content: bridge.confirm(task_id, title, content, cancellation)
            confirm_file_cb = lambda title, content: bridge.confirm_file(task_id, title, content, cancellation)
            progress_cb = bridge.progress

            worker = _WorkbenchWorker(
                user_message=text,
                workspace_dir=ws_dir,
                model_cfg=model_cfg,
                messages=messages,
                tool_calls=tool_calls,
                plan_confirm=self._plan_confirm,
                confirm_cb=confirm_cb,
                confirm_file_cb=confirm_file_cb,
                approval_policy=approval_policy,
                skill_snapshot=skill_snapshot,
                progress_cb=progress_cb,
                task_id=task_id,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
                cancellation=cancellation,
                model_adapter=model_adapter,
                memory_binding=memory_binding,
                context_memory=copy.deepcopy(conv.get('context_memory')),
                image_attachments=valid_images,
                image_data_urls=prepared_image_urls,
                raw_user_prompt=user_text,
                checkpoint=checkpoint,
            )
            self._agent_worker = worker
            self._set_transient_status('正在分析项目…' if self.language == 'zh' else 'Analyzing project…')
            worker.completed.connect(self._on_agent_completed)
            worker.failed.connect(self._on_agent_failed)
            worker.finished.connect(
                self._on_worker_thread_finished, Qt.ConnectionType.QueuedConnection,
            )
            worker.start()
            worker_started = True
            self.input.clear()
            self._clear_attachments()
            self._sync_running_state()
        except Exception as exc:
            if not worker_started:
                if checkpoint is not None and hasattr(checkpoint, 'mark_completed'):
                    try:
                        checkpoint.mark_completed()
                    except Exception:
                        pass
                GLOBAL_WORKSPACE_GATE.release_owner(task_id)
                if self._active_task and self._active_task.get('id') == task_id:
                    self._active_task = None
                self._agent_worker = None
                conv['messages'] = prev_messages
                conv['tool_calls'] = prev_tool_calls
                try:
                    save_workspace(ws)
                except Exception:
                    pass
                self._render_conversation(ws, conv)
                self._clear_transient_status()
                self._sync_running_state()
                show_error(
                    self,
                    self._title(),
                    '启动工作台任务失败' if self.language == 'zh' else 'Failed to start workbench task',
                    redact_error(str(exc)) or type(exc).__name__,
                )

    def _validate_workspace_relative_path(self, relative_path: str, workspace_dir: str):
        """Use the runtime's canonical path validator for tool-bound workspace refs."""
        from tools.agent_runtime import validate_path
        return validate_path(str(relative_path or ''), workspace_dir)

    def _build_model_adapter_for_task(self, model_cfg: dict):
        """Optional host injection seam; production resolves the selected config in runtime."""
        return None

    def _task_is_current(self, task_id: str, *, allow_stopped: bool = False) -> bool:
        task = self._active_task
        if not task or task.get('id') != task_id or task.get('invalidated') or self._closing:
            return False
        token = task.get('cancellation')
        if token is not None and token.is_cancelled() and not (allow_stopped and task.get('stop_requested')):
            return False
        ws = self._workspace_session or {}
        conv = self._active_conversation_of(ws) if ws else None
        return (
            str(ws.get('id') or '') == task.get('workspace_id')
            and str((conv or {}).get('id') or '') == task.get('conversation_id')
            and os.path.realpath(str(ws.get('workspace_dir') or '')) == task.get('workspace_dir')
        )

    def _cancel_for_context_change(self, workspace_id: str, conversation_id: str, workspace_dir: str):
        task = self._active_task
        if not task:
            return
        target_dir = os.path.realpath(str(workspace_dir or ''))
        if (str(workspace_id or '') != task.get('workspace_id')
                or str(conversation_id or '') != task.get('conversation_id')
                or target_dir != task.get('workspace_dir')):
            self._invalidate_active_task('workbench context changed')

    def _invalidate_active_task(self, reason: str):
        task = self._active_task
        if not task or task.get('invalidated'):
            return
        task['invalidated'] = True
        token = task.get('cancellation')
        if token is not None:
            token.cancel(reason)
        if self._bridge is not None:
            self._bridge.cancel_task(str(task.get('id') or ''))
        # Do NOT release GLOBAL_WORKSPACE_GATE here: the worker thread may still be
        # unwinding. Ownership is released strictly in _on_worker_thread_finished.
        if self._agent_worker is not None:
            if self._agent_worker not in self._stale_workers:
                self._stale_workers.append(self._agent_worker)
            self._agent_worker = None
        self._clear_transient_status()
        self._clear_stream_preview()
        self._sync_running_state()

    def _set_transient_status(self, text: str):
        """显示或更新执行中的瞬态状态指示器，不持久化到消息历史。"""
        if self._closing:
            return
        self._transient_text = str(text or '')
        if self._transient_holder is None:
            import time
            from ui.thinking_indicator import ThinkingIndicator
            self._transient_started = time.monotonic()
            if getattr(self, '_transient_clock', None) is None:
                self._transient_clock = QTimer(self)
                self._transient_clock.setInterval(1000)
                self._transient_clock.timeout.connect(self._tick_transient_status)
            self._transient_clock.start()
            bubble = QFrame()
            bubble.setObjectName('detail-summary-card')
            bl = QVBoxLayout(bubble)
            bl.setContentsMargins(10, 6, 10, 6)
            indicator = ThinkingIndicator(bubble, text=text)
            indicator.setObjectName('agent-transient-indicator')
            indicator.start()
            bl.addWidget(indicator)

            wrap = QHBoxLayout()
            wrap.addWidget(bubble)
            wrap.addStretch(1)
            holder = QWidget()
            holder.setLayout(wrap)
            self._transient_holder = holder
            self._transient_indicator = indicator

            self._insert_thread_widget(holder)
        else:
            self._tick_transient_status()
        self._follow_scroll_if_at_bottom()

    def _tick_transient_status(self):
        """运行中指示器：当前步骤 · 已用秒数，让用户知道没有卡住。"""
        import time
        if self._transient_indicator is None:
            return
        elapsed = int(time.monotonic() - getattr(self, '_transient_started', time.monotonic()))
        text = getattr(self, '_transient_text', '')
        parts = [text] if text else []
        live_perf = getattr(self, '_live_perf_stats', None)
        if isinstance(live_perf, dict) and not getattr(self, '_live_perf_in_tool', False):
            try:
                tps = float(live_perf.get('tokens_per_sec') or 0.0)
            except (TypeError, ValueError):
                tps = 0.0
            if tps > 0.0:
                parts.append(f'⚡ {tps:.1f} tok/s')
        if elapsed >= 1:
            parts.append(f'{elapsed}s')
        try:
            self._transient_indicator.set_text(' · '.join(parts))
        except RuntimeError:
            self._transient_indicator = None
            self._transient_holder = None

    def _clear_transient_status(self):
        """清理并销毁瞬态指示器。"""
        self._live_perf_stats = None
        self._live_perf_in_tool = False
        clock = getattr(self, '_transient_clock', None)
        if clock is not None:
            try:
                clock.stop()
            except RuntimeError:
                pass
        if self._transient_holder is not None:
            if self._transient_indicator is not None:
                try:
                    self._transient_indicator.stop()
                except RuntimeError:
                    pass
            self.scroll.remove_widget(self._transient_holder)
            self._transient_holder = None
            self._transient_indicator = None
            self._sync_thread_empty()

    def _stop(self):
        if self._vision_worker is not None:
            self._pending_vision = None
            self._vision_worker.requestInterruption()
            self._clear_transient_status()
            self._sync_running_state()
            return
        task = self._active_task
        from tools.agent_diag import log_agent_event
        log_agent_event('wb_stop_requested', task=str((task or {}).get('id') or ''))
        if task and not task.get('invalidated'):
            if task.get('stop_requested'):
                return
            task['stop_requested'] = True
            token = task.get('cancellation')
            if token is not None:
                token.cancel('cancelled')
            if self._bridge is not None:
                self._bridge.cancel_task(str(task.get('id') or ''))
        elif self._agent_worker is not None:
            self._agent_worker.stop()
        self._clear_stream_preview()
        if not self._closing:
            self._set_transient_status('正在停止…' if self.language == 'zh' else 'Stopping…')
        self._sync_running_state()

    def confirm_pending_exit(self, approved: frozenset[str] = frozenset()) -> frozenset[str] | None:
        """Only approve the runs shown in this exit attempt. Keep them until exit succeeds."""
        pending = frozenset(self._pending_saves)
        if pending <= approved:
            return pending
        spaces = {item['session_id'] for item, _ in self._pending_saves.values()}
        zh = self.language == 'zh'
        discard = confirm_action(
            self.window(), 'Agent 结果尚未保存' if zh else 'Unsaved Agent results',
            (f'{len(spaces)} 个工作区共有 {len(pending)} 条结果仅暂存在内存中。'
             '退出将丢失这些回答和工具记录。取消退出可返回工作台点击“重试保存”。'
             if zh else
             f'{len(pending)} results across {len(spaces)} workspaces are only in memory. '
             'Exiting will lose these answers and tool records. Cancel to return to the workbench and retry saving.'),
            confirm_text='全部放弃并退出' if zh else 'Discard all and exit', danger=True,
        )
        # A worker may finish while the modal dialog processes queued signals.
        return pending if discard and pending == self._pending_saves.keys() else None

    def _retry_unsaved_result(self):
        if not self._pending_saves or self._agent_worker is not None or self._closing:
            return
        current = (self._workspace_session or {}).get('id')
        pending, answer = next((item for item in self._pending_saves.values() if item[0]['session_id'] == current),
                               next(iter(self._pending_saves.values())))
        try:
            outcome = commit_conversation_result(**pending)
            if outcome['status'] == 'missing':
                raise OSError('原会话已不存在' if self.language == 'zh' else 'Original conversation no longer exists')
        except (OSError, TypeError, ValueError) as exc:
            zh = self.language == 'zh'
            if confirm_action(
                self, '暂存结果仍未保存' if zh else 'Result is still unsaved',
                redact_error(str(exc)) + ('\n是否复制本轮回答并放弃这条待保存记录？取消可继续保留并重试。'
                                          if zh else '\nCopy the answer and discard this pending save? Cancel to keep it for retry.'),
                confirm_text='复制并放弃暂存' if zh else 'Copy and discard', danger=True,
            ):
                if answer:
                    QApplication.clipboard().setText(answer)
                self._pending_saves.pop(pending['run_id'], None)
                self.retry_save_btn.setVisible(bool(self._pending_saves))
                self._save_error_persistent = bool(self._pending_saves)
                self._clear_transient_status()
                if current == pending['session_id']:
                    self._select_workspace(current, select_last_conv=True)
            return
        self._pending_saves.pop(pending['run_id'], None)
        self._save_error_persistent = False
        self.retry_save_btn.setVisible(bool(self._pending_saves))
        self._clear_transient_status()
        if (self._workspace_session or {}).get('id') == pending['session_id']:
            self._select_workspace(pending['session_id'], select_last_conv=True)
        else:
            self._refresh_space_tree()
        if outcome['status'] == 'stale':
            show_warning(self, self._title(), '对话已变化，结果已存入冲突记录。'
                         if self.language == 'zh' else 'Conversation changed. Saved as a conflicting run.')

    def _on_agent_completed(self, task_id: str, final_answer: str, messages: list, tool_calls: list):
        from tools.agent_diag import log_agent_event
        log_agent_event('wb_result_received', task=task_id, answer_chars=len(final_answer), tools=len(tool_calls))
        # Manual stop can still return confirmed tool receipts for this exact
        # conversation. Context switches/shutdown always invalidate the run.
        if not self._task_is_current(task_id, allow_stopped=True):
            return
        # Drain transient progress while the worker still owns the current
        # task identity; a fast terminal run may finish before the timer tick.
        self._flush_progress()
        self._clear_transient_status()
        task = self._active_task
        checkpoint = task.get('checkpoint') if isinstance(task, dict) else None
        if checkpoint is not None and hasattr(checkpoint, 'mark_completed'):
            try:
                checkpoint.mark_completed()
            except Exception:
                pass
        touched_files = tuple(getattr(checkpoint, 'touched_files', ()) or ())
        persisted_messages = list(messages or [])
        user_turn = next((i for i, item in enumerate(persisted_messages)
                          if isinstance(item, dict) and item.get('role') == 'user'
                          and item.get('id') == task.get('user_message_id')),
                         len(persisted_messages))
        answer_message = next((item for item in reversed(persisted_messages[user_turn + 1:])
                               if isinstance(item, dict) and item.get('role') == 'assistant'
                               and not item.get('tool_calls') and item.get('content') == final_answer), None)
        if final_answer and answer_message is None:
            answer_message = {'id': 'wb-final-' + uuid.uuid4().hex,
                              'role': 'assistant', 'content': str(final_answer)}
            persisted_messages.append(answer_message)
        if answer_message is not None and touched_files:
            answer_message['checkpoint_run_id'] = task_id
            answer_message['checkpoint_file_count'] = len(touched_files)
        worker_perf = getattr(self._agent_worker, 'perf_stats', None)
        if worker_perf is None and isinstance(answer_message, dict):
            worker_perf = answer_message.get('perf_stats')
        if answer_message is not None and worker_perf:
            answer_message['perf_stats'] = worker_perf
        reason = getattr(self._agent_worker, 'failure_reason', '')
        if answer_message and answer_message.get('verification_failed'):
            reason = 'verification_failed'
        elif reason and answer_message is not None:
            message_id = str(answer_message.get('id') or '')
            if message_id:
                self._failure_messages[message_id] = reason
        submission = dict(
            session_id=task['workspace_id'], conversation_id=task['conversation_id'],
            expected_workspace_revision=task['workspace_revision'],
            expected_conversation_revision=task['conversation_revision'],
            messages=persisted_messages, tool_calls=list(tool_calls or []),
            context_memory=getattr(self._agent_worker, 'context_memory', None),
            run_id=task_id, base_message_count=task['base_message_count'],
            base_tool_call_count=task['base_tool_call_count'],
        )
        try:
            committed = commit_conversation_result(**submission)
            if committed['status'] == 'missing':
                raise OSError('Original conversation is missing')
        except (OSError, TypeError, ValueError):
            self._clear_stream_preview()
            self._pending_saves[task_id] = (submission, str(final_answer or ''))
            self.retry_save_btn.show()
            self._save_error_persistent = True
            self._set_transient_status(
                '⚠️ 任务结果仅暂存在内存，退出前请点击“重试保存”或复制正文。'
                if self.language == 'zh' else
                '⚠️ Could not save the result to disk. Output is preserved in memory; keep this window open.'
            )
            if self._task_is_current(task_id, allow_stopped=True) and str(final_answer or '').strip():
                self._append_message('assistant', str(final_answer or ''))
            return
        self._save_error_persistent = False
        self.retry_save_btn.setVisible(bool(self._pending_saves))
        ws = committed['workspace']
        if not ws:
            self._clear_stream_preview()
            return
        conv = next((item for item in ws.get('conversations') or []
                     if str(item.get('id') or '') == task['conversation_id']), None)
        if conv is None:
            self._clear_stream_preview()
            return
        if committed['status'] == 'stale':
            self._set_transient_status('对话已更新；本轮结果已单独保留，未覆盖新记录。' if self.language == 'zh'
                                       else 'Conversation changed. This result was preserved separately.')
        if self._task_is_current(task_id, allow_stopped=True):
            self._workspace_session = ws
            ws_dir = str(ws.get('workspace_dir') or '')
            if touched_files and ws_dir:
                self._run_checkpoints[task_id] = (ws_dir, checkpoint)
            same_conv_key = (
                getattr(self, '_rendered_conversation_key', None)
                == (task['workspace_id'], task['conversation_id'])
            )
            if committed['status'] != 'stale' and same_conv_key:
                # In-place finalization: zero scroll.clear() full DOM rebuild!
                bubble = self._finalize_stream_bubble_in_place(
                    final_answer,
                    reason=reason,
                    ws_dir=ws_dir,
                    new_tool_calls=list(tool_calls or [])[task['base_tool_call_count']:],
                    run_id=task_id if touched_files else '',
                    touched_count=len(touched_files),
                    perf_stats=worker_perf,
                )
                if bubble is not None:
                    self._follow_scroll_if_at_bottom()
            else:
                self._clear_stream_preview()
                self._render_conversation(ws, conv)
            if ws_dir and os.path.isdir(ws_dir):
                self._refresh_tree(ws_dir)
            self._refresh_space_tree(select_ws_id=task['workspace_id'],
                                     select_conv_id=task['conversation_id'])
            # 同步共享模型健康态横幅：本次命中宕机时展示切换备用模型/设置入口，正常完成时收起横幅
            from tools.llm_health import get_model_health
            profile_id = str(task.get('profile_id') or '')
            entry = get_model_health(profile_id) if profile_id else None
            if entry is not None and entry.status == 'down' and entry.last_error is not None:
                self.refresh_llm_health_banner(explicit_diagnostic=entry.last_error)
            elif not reason:
                self._hide_llm_banner()

    def _finalize_stream_bubble_in_place(
        self,
        final_answer: str,
        *,
        reason: str = '',
        ws_dir: str = '',
        new_tool_calls: list | None = None,
        run_id: str = '',
        touched_count: int = 0,
        perf_stats: dict | None = None,
    ):
        """Finalize the active streaming bubble in place into Markdown without rebuilding the thread."""
        zh = self.language == 'zh'
        body = _strip_role_prefix(final_answer)
        if body.strip() == 'Agent 执行失败（MODEL_FAILED:MalformedToolCallError）。':
            body = (
                '工具参数未能解析，失败原因和步骤数未知。\n\n技术详情：MODEL_FAILED:MalformedToolCallError'
                if zh else
                'Tool arguments could not be parsed. Cause and step count are unknown.\n\nDetails: MODEL_FAILED:MalformedToolCallError'
            )
        if reason == 'verification_failed':
            # A rejected draft must not remain visible or be copied as the final answer.
            self._clear_stream_preview()
        bubble = self._stream_holder
        self._stream_holder = None
        self._stream_body_text = ''
        if bubble is None:
            if not body and not new_tool_calls:
                return None
            if reason:
                detail = body if reason == 'verification_failed' else empty_answer_text(reason, self.language)
                bubble = self._append_message('assistant', detail, status='failed')
            else:
                bubble = self._append_message(
                    'assistant',
                    body or ('本轮已完成文件更新：' if zh else 'Files updated in this turn:'),
                )
        else:
            try:
                if reason:
                    bubble.show_error(
                        empty_answer_text(reason, self.language),
                        '请检查本轮执行步骤再继续。' if zh else 'Review the steps from this turn before continuing.',
                    )
                else:
                    bubble.mark_complete(body or ('本轮已完成。' if zh else 'Completed.'))
            except RuntimeError:
                bubble = self._append_message('assistant', body)

        # Show file links immediately, then enrich them with line counts off-thread.
        artifacts: list[dict] = []
        seen_paths: set[str] = set()
        for call in new_tool_calls or ():
            if not isinstance(call, dict) or call.get('error'):
                continue
            tool_name = str(call.get('tool') or '')
            if tool_name not in _ARTIFACT_TOOLS:
                continue
            args = call.get('args') if isinstance(call.get('args'), dict) else {}
            rel = str(args.get('path') or '').strip().replace('\\', '/')
            if not rel:
                continue
            key = os.path.normcase(rel)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            action = (
                '已生成' if tool_name == 'create_ppt'
                else ('已修改' if tool_name in {'edit_file', 'multi_edit'} else '已写入')
            ) if zh else ('Created' if tool_name == 'create_ppt' else 'Updated')
            exists = bool(ws_dir and self._resolve_safe_workspace_artifact(rel, ws_dir))
            artifacts.append({
                'path': rel,
                'action': action,
                'exists': exists,
                'status': 'A' if tool_name == 'create_ppt' else 'M',
            })
        if artifacts:
            bubble.set_artifacts(artifacts, zh=zh)
            if run_id and ws_dir:
                self._history_pending[run_id] = (bubble, artifacts, False)
                self._start_checkpoint_scan(ws_dir)
            self._refresh_workspace_changes(
                force=True,
                select_rel=artifacts[0]['path'],
                auto_open_if_changed=True,
            )
        elif touched_count > 0:
            self._refresh_workspace_changes(force=True, auto_open_if_changed=True)
        if run_id and touched_count > 0:
            bubble.set_rollback_run(run_id, zh=zh, file_count=touched_count)
            bubble.rollback_requested.connect(self._rollback_run_changes)
        if not reason and perf_stats:
            bubble.set_perf_stats(perf_stats, zh=zh, live=False)
        return bubble

    def _start_checkpoint_scan(self, ws_dir: str) -> None:
        # Collapse rapid switches into one pending batch. Only one thread uses the count cache.
        if self._closing or self._history_worker is not None or not ws_dir:
            return
        if not self._history_pending and not self._scan_interrupted:
            return
        self._history_targets, self._history_pending = self._history_pending, {}
        runs = {rid: bool(artifacts) for rid, (_, artifacts, _) in self._history_targets.items()}
        ws = self._workspace_session or {}
        conv = self._active_conversation_of(ws) or {}
        origins = {
            (ws.get('id'), conv.get('id'), msg['id']) for msg in conv.get('messages') or ()
            if msg.get('role') == 'user' and msg.get('id')
        }
        worker = _CheckpointWorker(
            self._history_gen, ws_dir, runs, self._scan_interrupted, self._line_count_cache, origins,
        )
        self._history_worker = worker
        self._scan_interrupted = False
        worker.loaded.connect(self._on_checkpoint_loaded)
        worker.interrupted_run.connect(self._on_interrupted_run)
        worker.finished.connect(self._on_checkpoint_finished, Qt.ConnectionType.QueuedConnection)
        worker.start()

    def _on_checkpoint_finished(self):
        worker = self.sender()
        if self._history_worker is worker:
            self._history_worker = None
            self._history_targets.clear()
            self._start_checkpoint_scan(str((self._workspace_session or {}).get('workspace_dir') or ''))
        worker.deleteLater()
        self._finish_shutdown_if_idle()

    def _on_checkpoint_loaded(self, gen: int, rid: str, cp, files: tuple, stats: dict) -> None:
        if self._closing or gen != self._history_gen or rid not in self._history_targets:
            return
        bubble, artifacts, bind_rollback = self._history_targets.pop(rid)
        zh = self.language == 'zh'
        follow_tail = self._is_thread_at_bottom()
        if stats:
            for item in artifacts:
                counts = stats.get(os.path.normcase(item['path']))
                if counts:
                    item['status'], item['added'], item['removed'] = counts
            bubble.set_artifacts(artifacts, zh=zh)
        if bind_rollback:
            self._run_checkpoints[rid] = (cp.workspace_dir, cp)
            bubble.set_rollback_run(rid, zh=zh, file_count=len(files))
            bubble.rollback_requested.connect(self._rollback_run_changes)
        if follow_tail:
            self._scroll_to_bottom()

    def _on_interrupted_run(self, gen: int, rid: str, cp, details: tuple) -> None:
        if self._closing or gen != self._history_gen or rid in self._run_checkpoints:
            return
        if (rid in self._history_pending or rid in self._pending_saves
                or rid == (self._active_task or {}).get('id')
                or rid == GLOBAL_WORKSPACE_GATE.active_owner(cp.workspace_dir)):
            return
        notice_id = 'wb-recovery-' + rid
        if self.scroll.bubble(notice_id) is not None:
            return
        # A rescan can run after the normal bubbles were already bound.
        conv = self._active_conversation_of(self._workspace_session or {}) or {}
        if any(msg.get('checkpoint_run_id') == rid for msg in conv.get('messages') or ()):
            return
        origin = cp.workbench_origin
        anchor = origin[2] if origin else ''
        if origin and (origin[:2] != self._rendered_conversation_key or self.scroll.bubble(anchor) is None):
            return
        paths, uncertain, valid = details
        zh = self.language == 'zh'
        if origin:
            text = ('本轮没有保存最终回复。' if zh else 'No final response was saved for this turn. ')
        else:
            text = ('此目录有旧任务未确认的写入，无法确定所属对话。' if zh else
                    'An older task left unconfirmed writes in this folder. Its conversation is unknown. ')
        confirmed = len(paths) - len(uncertain)
        if confirmed:
            text += (f'已记录 {confirmed} 个文件的变更。' if zh else f'Changes were recorded for {confirmed} file(s). ')
        if uncertain:
            text += (f'有 {len(uncertain)} 个文件的写入结果待核对。' if zh else
                     f'Write status is uncertain for {len(uncertain)} file(s). ')
        text += ('请先查看差异，再决定是否继续。' if zh else 'Review the current changes before continuing.')
        if not valid:
            text += (' 备份校验未通过，无法撤销。' if zh else ' Backup verification failed. Undo is unavailable.')
        # Display only. Never add a synthetic answer or repeat a model request.
        bubble = self.scroll.append_message(
            {'id': notice_id, 'role': 'assistant', 'content': text},
            after_id=anchor, follow=self._is_thread_at_bottom(),
        )
        artifacts = []
        for rel, exists in paths.items():
            pending = rel in uncertain
            action = ('待核对' if pending else '已记录') if zh else ('Check write' if pending else 'Recorded')
            artifacts.append({'path': rel, 'action': action, 'exists': exists})
        bubble.set_artifacts(artifacts, zh=zh)
        self._sync_thread_empty()
        if valid:
            self._run_checkpoints[rid] = (cp.workspace_dir, cp)
            bubble.set_rollback_run(rid, zh=zh, file_count=len(paths))
            bubble.rollback_requested.connect(self._rollback_run_changes)

    def _rollback_run_changes(self, run_id: str) -> None:
        from tools.workbench.checkpoint import ShadowCheckpointManager

        zh = self.language == 'zh'
        rid = str(run_id or '')
        sender_bubble = self.sender()
        generation = self._history_gen
        cur_ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '')
        cur_ws_norm = os.path.normcase(os.path.realpath(os.path.abspath(cur_ws_dir))) if cur_ws_dir else ''
        entry = self._run_checkpoints.get(rid)
        if not cur_ws_norm or not os.path.isdir(cur_ws_dir):
            show_warning(self, self._title(), '请先切回原工作目录再撤销。' if zh else 'Switch back to the original workspace first.')
            return
        if entry is not None:
            cached_ws_norm = os.path.normcase(os.path.realpath(os.path.abspath(str(entry[0] or '')))) if entry[0] else ''
            if cached_ws_norm != cur_ws_norm:
                show_warning(
                    self,
                    '撤销本轮修改' if zh else 'Undo run changes',
                    '当前工作区目录已切换，该轮备份归属原工作区目录，不能恢复到当前目录；切回原目录后仍可撤回。'
                    if zh else
                    'Workspace directory changed; this backup belongs to the original directory. Switch back to roll back.',
                )
                return
        if entry is None:
            cp = ShadowCheckpointManager.open_existing(rid, cur_ws_dir) if cur_ws_dir else None
            if cp is not None:
                entry = (cur_ws_dir, cp)
                self._run_checkpoints[rid] = entry
        if entry is None:
            if sender_bubble is not None and hasattr(sender_bubble, 'mark_rollback_expired'):
                try:
                    sender_bubble.mark_rollback_expired(zh=zh)
                except RuntimeError:
                    pass
            show_warning(
                self,
                self._title(),
                '未找到匹配当前工作区的影子备份记录（可能已过期或归属其他目录）。'
                if zh else
                'No matching checkpoint found for the current workspace directory.',
            )
            return
        ws_dir, checkpoint = entry
        if cur_ws_dir:
            ws_dir = cur_ws_dir
        valid_backup = (
            checkpoint.has_valid_backup(expected_workspace_dir=ws_dir)
            if hasattr(checkpoint, 'has_valid_backup') else True
        )
        if not valid_backup:
            self._run_checkpoints.pop(rid, None)
            if sender_bubble is not None and hasattr(sender_bubble, 'mark_rollback_expired'):
                try:
                    sender_bubble.mark_rollback_expired(zh=zh)
                except RuntimeError:
                    pass
            show_warning(
                self,
                '撤销本轮修改' if zh else 'Undo run changes',
                '该轮影子备份已过期、工作区目录不匹配或原件校验缺失，已撤下撤回入口。'
                if zh else
                'Checkpoint backup is expired, mismatched, or missing; rollback entry withdrawn.',
            )
            return

        touched = tuple(checkpoint.touched_files)
        scope = '\n'.join(f'• {path}' for path in touched)
        if not confirm_action(
            self, '确认撤销整轮修改' if zh else 'Confirm undo of entire run',
            (f'差异可能包含多轮改动。本次仅撤销轮次 {rid[:12]}，涉及以下 {len(touched)} 个文件：\n{scope}'
             if zh else f'The diff may span multiple runs. Undo only run {rid[:12]} ({len(touched)} files):\n{scope}'),
            confirm_text='继续撤销' if zh else 'Continue', danger=True,
        ):
            return
        current = str((self._workspace_session or {}).get('workspace_dir') or '')
        if (self._closing or generation != self._history_gen or not current
                or os.path.normcase(os.path.realpath(current)) != cur_ws_norm):
            return
        created_files = tuple(getattr(checkpoint, 'created_files', ()) or ())
        remove_created = True
        if created_files:
            preview = '\n'.join(f'• {p}' for p in created_files[:10])
            if len(created_files) > 10:
                preview += f'\n… 共 {len(created_files)} 个新建文件' if zh else f'\n… {len(created_files)} created files total'
            remove_created = bool(confirm_action(
                self,
                '同时移除本轮新建文件？' if zh else 'Also remove newly created files?',
                (
                    f'本轮除修改/删除已有文件外，还新建了以下文件：\n{preview}\n\n'
                    '选择「移除」将仅删除仍与 Agent 写入版本一致的新建文件（用户改过的会自动保留）；'
                    '选择「取消」则保留这些新建文件，仅还原被修改和删除的已有文件。'
                    if zh else
                    f'This run also created:\n{preview}\n\n'
                    'Confirm to remove created files that still match the Agent-written version; '
                    'Cancel to keep created files and only restore modified/deleted files.'
                ),
                confirm_text='移除新建文件' if zh else 'Remove created files',
                danger=True,
            ))

        current = str((self._workspace_session or {}).get('workspace_dir') or '')
        if (self._closing or generation != self._history_gen or not current
                or os.path.normcase(os.path.realpath(current)) != cur_ws_norm):
            return
        rb_owner = f'rollback-{rid}-{uuid.uuid4().hex[:8]}'
        if not GLOBAL_WORKSPACE_GATE.try_acquire(ws_dir, rb_owner):
            show_warning(
                self,
                '撤销本轮修改' if zh else 'Undo run changes',
                '该工作区目录（或其父/子目录）当前正忙，请等待运行中的任务或撤回结束后再执行撤销。'
                if zh else
                'This workspace directory (or an overlapping parent/child directory) is busy; try again once finished.',
            )
            return
        worker = None
        worker_started = False
        try:
            if sender_bubble is not None:
                self._rollback_bubbles[rb_owner] = sender_bubble
            self._set_transient_status('正在后台撤销本轮文件修改…' if zh else 'Rolling back workspace changes…')
            worker = _RollbackWorker(rid, ws_dir, checkpoint, rb_owner, remove_created=remove_created)
            self._rollback_workers.append(worker)
            worker.completed.connect(
                lambda r_id, w_dir, rep, oid=rb_owner: self._on_rollback_completed(r_id, w_dir, rep, oid),
                Qt.ConnectionType.QueuedConnection,
            )
            worker.finished.connect(
                lambda w=worker, oid=rb_owner: self._on_rollback_worker_finished(w, oid),
                Qt.ConnectionType.QueuedConnection,
            )
            worker.start()
            worker_started = True
        except Exception as exc:
            if not worker_started:
                if worker is not None and worker in self._rollback_workers:
                    self._rollback_workers.remove(worker)
                self._rollback_bubbles.pop(rb_owner, None)
                GLOBAL_WORKSPACE_GATE.release_owner(rb_owner)
                self._clear_transient_status()
                show_error(
                    self,
                    '撤销本轮修改' if zh else 'Undo run changes',
                    '启动后台撤回任务失败' if zh else 'Failed to start rollback worker',
                    redact_error(str(exc)) or type(exc).__name__,
                )

    def _on_rollback_completed(self, run_id: str, ws_dir: str, report, owner_id: str) -> None:
        zh = self.language == 'zh'
        bubble = self._rollback_bubbles.pop(owner_id, None)
        if report.ok:
            if bubble is not None and hasattr(bubble, 'mark_rolled_back'):
                try:
                    bubble.mark_rolled_back(zh=zh)
                except RuntimeError:
                    pass
            self._run_checkpoints.pop(str(run_id or ''), None)
            self._history_targets.pop(run_id, None)
            self._history_pending.pop(run_id, None)
            self.scroll.remove_message('wb-recovery-' + run_id)
        current = str((self._workspace_session or {}).get('workspace_dir') or '')
        if self._closing or not current or os.path.normcase(os.path.realpath(current)) != os.path.normcase(os.path.realpath(ws_dir)):
            return
        if os.path.isdir(ws_dir):
            self._refresh_tree(ws_dir)
            self._refresh_workspace_changes(force=True)
            notice_id = 'wb-recovery-' + run_id
            if not report.ok and self.scroll.bubble(notice_id) is not None:
                # Rebuild from the remaining manifest entries after a partial undo.
                self.scroll.remove_message(notice_id)
                self._run_checkpoints.pop(run_id, None)
                self._scan_interrupted = True
                self._start_checkpoint_scan(ws_dir)
        parts: list[str] = []
        removed_created = tuple(getattr(report, 'removed_created', ()) or ())
        restored_existing = tuple(p for p in (report.restored or ()) if p not in removed_created)
        if restored_existing:
            parts.append((f'已还原 {len(restored_existing)} 个文件：' if zh else f'Restored {len(restored_existing)} files: ')
                         + ', '.join(restored_existing))
        if removed_created:
            parts.append((f'已移除 {len(removed_created)} 个本轮新建文件：' if zh else f'Removed {len(removed_created)} created files: ')
                         + ', '.join(removed_created))
        if getattr(report, 'already_restored', ()):
            parts.append((f'此前已恢复 {len(report.already_restored)} 个文件（未重复改写）：' if zh else f'Already restored {len(report.already_restored)} files: ')
                         + ', '.join(report.already_restored))
        if report.skipped_modified:
            parts.append(
                (f'已保护跳过 {len(report.skipped_modified)} 个冲突/已被用户编辑或占用的文件：' if zh
                 else f'Skipped {len(report.skipped_modified)} conflicted/modified files: ')
                + ', '.join(report.skipped_modified)
            )
        if getattr(report, 'skipped_created_unconfirmed', ()):
            parts.append(
                (f'保留 {len(report.skipped_created_unconfirmed)} 个未确认移除的新建文件：' if zh
                 else f'Kept {len(report.skipped_created_unconfirmed)} unconfirmed created files: ')
                + ', '.join(report.skipped_created_unconfirmed)
            )
        if report.errors:
            parts.append(('回滚失败：' if zh else 'Rollback errors: ') + '; '.join(report.errors))
        summary = '\n'.join(parts) or ('无需恢复的文件。' if zh else 'No files needed restoration.')
        self._set_transient_status(summary.splitlines()[0])
        if report.skipped_modified or getattr(report, 'skipped_created_unconfirmed', ()) or report.errors:
            show_warning(self, '撤销本轮修改' if zh else 'Undo run changes', summary)

    def _on_rollback_worker_finished(self, worker: _RollbackWorker, owner_id: str) -> None:
        if worker in self._rollback_workers:
            self._rollback_workers.remove(worker)
        self._rollback_bubbles.pop(owner_id, None)
        GLOBAL_WORKSPACE_GATE.release_owner(owner_id)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass
        self._finish_shutdown_if_idle()

    def _on_agent_failed(self, task_id: str, error_text: str):
        """工作台 Agent 子线程异常兜底：在主线程复位按钮并提示，绝不闪退。"""
        if not self._task_is_current(task_id):
            return
        self._clear_transient_status()
        self._clear_stream_preview()
        zh = self.language == 'zh'
        from tools.llm_health import classify_llm_error
        diag = classify_llm_error(message=error_text)
        self.refresh_llm_health_banner(explicit_diagnostic=diag)
        self._append_message('assistant',
            (f'⚠️ 工作台任务异常：{error_text}' if zh
             else f'⚠️ Workbench task error: {error_text}'))
        show_error(self, self._title(),
                   '工作台任务执行出错' if zh else 'Workbench task error',
                   error_text)

    def _on_worker_thread_finished(self, task_id: str | None = None,
                                   worker: _WorkbenchWorker | None = None):
        """Drop the QThread reference only after Qt reports its native thread ended."""
        if worker is None:
            worker = self.sender()
        if not task_id:
            task_id = str(getattr(worker, 'task_id', '') or '')
        was_current = (
            self._agent_worker is worker
            or (self._active_task is not None and self._active_task.get('id') == task_id)
        )
        was_stale = worker in self._stale_workers
        if was_stale:
            self._stale_workers.remove(worker)
        if self._agent_worker is worker:
            self._agent_worker = None
        if worker is not None:
            cp = getattr(worker, 'checkpoint', None)
            if cp is not None and hasattr(cp, 'mark_completed'):
                try:
                    cp.mark_completed()
                except Exception:
                    pass
            try:
                worker.deleteLater()
            except RuntimeError:
                pass
        if self._active_task and self._active_task.get('id') == task_id:
            self._active_task = None
        if task_id:
            GLOBAL_WORKSPACE_GATE.release_owner(task_id)
        # The user may have switched back before the cancelled worker drained.
        if (was_stale and not self._closing
                and (worker.workspace_id, worker.conversation_id) == self._rendered_conversation_key):
            self._scan_interrupted = True
            self._start_checkpoint_scan(str((self._workspace_session or {}).get('workspace_dir') or ''))
            self._refresh_workspace_changes(force=True)
        if was_current or self._agent_worker is None:
            live_group = getattr(self, '_live_step_group', None)
            if live_group is not None:
                live_group.finish()
                self._live_step_group = None
            if not getattr(self, '_save_error_persistent', False):
                self._clear_transient_status()
            self._clear_stream_preview()
        self._finish_shutdown_if_idle()

        self._sync_running_state()

    def agent_is_running(self) -> bool:
        return bool(self._agent_worker is not None or self._stale_workers or self._rollback_workers
                    or self._vision_worker is not None or self._history_worker is not None
                    or self._changes_worker is not None or self._stale_changes_workers
                    or self._ping_worker is not None or self._stale_ping_workers)

    def _finish_shutdown_if_idle(self):
        if not self._closing or self._shutdown_complete or self.agent_is_running():
            return
        if self._bridge is not None:
            self._bridge.cancel_all()
            self._bridge.deleteLater()
            self._bridge = None
        self._shutdown_complete = True
        if self._close_pending:
            QTimer.singleShot(0, self.close)

    def agent_shutdown_cleanup(self) -> bool:
        """Request cancellation and report completion without waiting on the GUI thread."""
        if self._shutdown_complete:
            return True
        if not self._closing:
            self._closing = True
            if self._progress_timer is not None:
                self._progress_timer.stop()
            if self._bridge is not None:
                self._bridge.cancel_all()
            task = self._active_task
            if task and task.get('cancellation') is not None:
                task['invalidated'] = True
                task['cancellation'].cancel('application shutdown')
            self._pending_vision = None
            for worker in [self._vision_worker, self._history_worker, self._changes_worker, *self._stale_changes_workers]:
                if worker is not None:
                    worker.requestInterruption()
            for worker in [self._agent_worker, *self._stale_workers]:
                if worker is not None:
                    worker.stop()
        self._finish_shutdown_if_idle()
        self._sync_running_state()
        return self._shutdown_complete

    def shutdown(self) -> bool:
        return self.agent_shutdown_cleanup()

    def dispose(self) -> bool:
        return self.agent_shutdown_cleanup()

    def closeEvent(self, event):
        if not self._closing and self.confirm_pending_exit() is None:
            event.ignore()
            return
        self._close_pending = True
        if self.agent_shutdown_cleanup():
            event.accept()
        else:
            event.ignore()

    def _flush_progress(self):
        if self._bridge is None or self._closing:
            return
        summary_parts = []
        body_parts = []

        def flush_deltas():
            if summary_parts:
                self._append_stream_delta('reasoning_delta', ''.join(summary_parts))
                summary_parts.clear()
            if body_parts:
                self._append_stream_delta('assistant_delta', ''.join(body_parts))
                body_parts.clear()

        for task_id, kind, content in self._bridge.take_progress():
            if not self._task_is_current(task_id, allow_stopped=kind in ('step', 'step_result')):
                continue
            if kind == 'context_budget':
                flush_deltas()
                safe_state = self._parse_context_budget_progress(content)
                if safe_state is not None:
                    self._show_context_budget_state(safe_state)
            elif kind == 'status' and content.startswith('turn_started:'):
                flush_deltas()
                self._live_perf_in_tool = False
                self._reset_stream_preview()
                self._set_transient_status('正在生成回复…' if self.language == 'zh' else 'Generating response…')
            elif kind == 'task_progress':
                flush_deltas()
                self._set_transient_status(
                    f'清单操作回执 {content} · 正在生成回复…' if self.language == 'zh'
                    else f'Checklist receipts {content} · Generating response…'
                )
            elif kind == 'perf_stats':
                flush_deltas()
                try:
                    perf = json.loads(content)
                except (TypeError, ValueError):
                    perf = None
                if isinstance(perf, dict):
                    self._live_perf_stats = perf
                    self._live_perf_in_tool = False
                    if self._stream_holder is not None:
                        try:
                            self._stream_holder.set_perf_stats(
                                perf,
                                zh=(self.language == 'zh'),
                                live=bool(perf.get('live')),
                            )
                        except RuntimeError:
                            pass
                    self._tick_transient_status()
            elif kind in ('step', 'step_result'):
                flush_deltas()
                try:
                    step = json.loads(content)
                except (TypeError, ValueError):
                    continue
                if not isinstance(step, dict):
                    continue
                call_id = str(step.get('call_id') or '')
                if kind == 'step':
                    self._live_perf_in_tool = True
                    self._reset_stream_preview()
                    self._append_step(step.get('name'), step.get('arguments'), call_id=call_id)
                else:
                    group = getattr(self, '_live_step_group', None)
                    if group is not None and isinstance(step.get('ok'), bool):
                        group.resolve_step(call_id, step['ok'])
            elif kind == 'reasoning_delta':
                self._live_perf_in_tool = False
                summary_parts.append(content)
            elif kind == 'assistant_delta':
                self._live_perf_in_tool = False
                body_parts.append(content)
            elif kind == 'tool_format_repair':
                try:
                    details = json.loads(content)
                    steps = int(details['completed_steps'])
                    retry = int(details['retry'])
                except (TypeError, ValueError, KeyError):
                    continue
                if self.language == 'zh':
                    explanation = {
                        'tool_argument_bytes': '工具参数超过字节上限',
                        'output_length': '工具调用因输出长度上限截断',
                        'large_file_arguments': '写文件参数未能解析，未收到明确长度终止信号',
                        'missing_tool_name': '工具名称缺失',
                        'missing_terminal': '工具响应未收到完整的结束信号',
                    }.get(details.get('failure_kind'), '工具参数格式未能解析')
                    self._set_transient_status(f'前 {steps} 步已完成。{explanation}，正在尝试第 {retry} 次修复。')
                else:
                    self._set_transient_status(f'{steps} steps completed. Repairing tool call (attempt {retry}).')
            elif kind in ('tool', 'status'):
                if kind == 'tool':
                    self._live_perf_in_tool = True
                if content == 'run_started':
                    self._set_transient_status('正在分析项目…' if self.language == 'zh' else 'Analyzing project…')
                elif content == 'budget_exhausted':
                    self._set_transient_status('已达到本轮预算上限' if self.language == 'zh' else 'Turn budget limit reached')
                elif content not in ('completed', 'cancelled', 'failed'):
                    self._set_transient_status(content)
        flush_deltas()

    def _append_stream_delta(self, kind: str, content: str):
        if not content or self._closing:
            return
        if self._stream_holder is None:
            self._stream_holder = self._append_message('assistant', '', status='pending')
            if isinstance(getattr(self, '_live_perf_stats', None), dict):
                self._stream_holder.set_perf_stats(
                    self._live_perf_stats,
                    zh=(self.language == 'zh'),
                    live=True,
                )
        try:
            if kind == 'reasoning_delta':
                self._stream_holder.thinking.add_delta(content, expand=False)
            else:
                remaining = max(0, (512 * 1024) - len(self._stream_body_text))
                chunk = content[:remaining]
                if chunk:
                    self._stream_body_text += chunk
                    self._stream_holder.append_stream_delta(chunk)
            self.scroll.note_activity()
        except RuntimeError:
            self._stream_holder = None
            self._stream_body_text = ''

    def _reset_stream_preview(self):
        self._clear_stream_preview()

    def _clear_stream_preview(self):
        if self._stream_holder is not None:
            self.scroll.remove_widget(self._stream_holder)
        self._stream_holder = None
        self._stream_body_text = ''
        self._sync_thread_empty()

    def _sync_thread_empty(self):
        if hasattr(self, 'thread_empty'):
            has_items = self.scroll.has_items()
            self.thread_empty.setVisible(not has_items)
            self.scroll.setVisible(has_items)

    def _insert_thread_widget(self, widget: QWidget):
        self.scroll.append_widget(widget, follow=not getattr(self, '_rendering_conversation', False))
        self._sync_thread_empty()

    def _is_thread_at_bottom(self) -> bool:
        bar = self.scroll.verticalScrollBar()
        return bar.maximum() - bar.value() <= 32

    def _scroll_to_bottom(self):
        self.scroll.scroll_to_bottom()

    def _follow_scroll_if_at_bottom(self):
        self.scroll.note_activity()

    def _append_step(self, name, arguments, *, call_id: str = ''):
        """工具调用以一行步骤显示（如“读取 README.md”），运行中归入同一个「正在执行」组。"""
        group = getattr(self, '_live_step_group', None)
        if group is None:
            group = _StepGroup(live=True, language=self.language)
            self._live_step_group = group
            self._insert_thread_widget(group)
        group.add_step(name, arguments, 'running', call_id=call_id)
        self._follow_scroll_if_at_bottom()

    def _append_message(self, role: str, content: str, *, message=None, status='complete'):
        data = dict(message or {})
        data.update(id=data.get('id') or uuid.uuid4().hex, role=role,
                    content=_strip_role_prefix(content), status=status)
        if role == 'user' and self._workspace_session:
            ws_dir = str(self._workspace_session.get('workspace_dir') or '')
            if ws_dir and not data.get('workspace_dir'):
                data['workspace_dir'] = ws_dir
        bubble = self.scroll.append_message(data, follow=not getattr(self, '_rendering_conversation', False))
        bubble.error_card.retry_btn.hide()
        if status == 'failed':
            bubble.error_card.set_reason(data['content'], '请检查本轮执行步骤再继续。' if self.language == 'zh'
                                         else 'Review the steps from this turn before continuing.')
        bubble.copy_error_requested.connect(QApplication.clipboard().setText)
        self._sync_thread_empty()
        return bubble

    # ── 产物文件安全打开 / 定位 / 预览 ────────────────────────────────────

    def _resolve_safe_workspace_artifact(self, target: str, workspace_dir: str = '') -> str:
        """Resolve a relative path or local file:// link strictly inside the bound workspace."""
        ws_dir = workspace_dir or str((self._workspace_session or {}).get('workspace_dir') or '')
        if not ws_dir or not os.path.isdir(ws_dir):
            return ''
        raw = str(target or '').strip()
        if not raw:
            return ''
        low = raw.casefold()
        if low.startswith(('http://', 'https://', 'javascript:', 'mailto:', 'data:')):
            return ''
        if low.startswith('file://'):
            url = QUrl(raw)
            local = url.toLocalFile()
            if not local:
                return ''
            raw = local
        else:
            raw = raw.split('#', 1)[0].split('?', 1)[0].strip()
        if not raw:
            return ''
        if os.path.isabs(raw):
            if not self._is_path_within_workspace(raw, ws_dir):
                return ''
            resolved = os.path.realpath(raw)
        else:
            ok, resolved, _err = self._validate_workspace_relative_path(raw, ws_dir)
            if not ok or not resolved:
                return ''
        return resolved if os.path.isfile(resolved) else ''

    def _on_chat_link_clicked(self, url_str: str):
        resolved = self._resolve_safe_workspace_artifact(url_str)
        if not resolved:
            return
        ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '')
        try:
            rel = os.path.relpath(resolved, os.path.realpath(ws_dir)).replace('\\', '/')
        except ValueError:
            return
        self._open_workspace_artifact(rel)

    def _open_workspace_artifact(self, rel_path: str):
        zh = self.language == 'zh'
        resolved = self._resolve_safe_workspace_artifact(rel_path)
        if not resolved:
            show_warning(
                self,
                '文件不可用' if zh else 'File unavailable',
                f'文件不存在或不在当前工作区内：{rel_path}' if zh else f'File missing or outside workspace: {rel_path}',
            )
            return
        ext = os.path.splitext(resolved)[1].lower()
        if ext not in _SAFE_DIRECT_OPEN_EXTS:
            # 安全白名单保护：仅允许受控文档/图片/文本直接打开，其余改为在资源管理器中定位
            self._reveal_workspace_artifact(rel_path)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(resolved))

    def _reveal_workspace_artifact(self, rel_path: str):
        zh = self.language == 'zh'
        resolved = self._resolve_safe_workspace_artifact(rel_path)
        if not resolved:
            show_warning(
                self,
                '文件不可用' if zh else 'File unavailable',
                f'文件不存在或不在当前工作区内：{rel_path}' if zh else f'File missing or outside workspace: {rel_path}',
            )
            return
        try:
            if os.name == 'nt':
                subprocess.Popen(['explorer', f'/select,{os.path.normpath(resolved)}'])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(resolved)))
        except OSError:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(resolved)))

    def _preview_workspace_artifact(self, rel_path: str):
        zh = self.language == 'zh'
        resolved = self._resolve_safe_workspace_artifact(rel_path)
        ws_dir = str((self._workspace_session or {}).get('workspace_dir') or '')
        if not resolved or not ws_dir:
            show_warning(
                self,
                '文件不可用' if zh else 'File unavailable',
                f'文件不存在或不在当前工作区内：{rel_path}' if zh else f'File missing or outside workspace: {rel_path}',
            )
            return
        self._toggle_context_panel(True)
        try:
            from tools.agent_runtime import execute_tool
            rel = os.path.relpath(resolved, os.path.realpath(ws_dir)).replace('\\', '/')
            result = execute_tool('read_file', {'path': rel}, ws_dir)
            if result.get('ok'):
                content = str(result.get('content') or result.get('data') or '')
            else:
                content = str(result.get('error') or ('读取失败' if zh else 'Read failed'))
        except Exception as exc:
            content = f'读取失败: {exc}' if zh else f'Read failed: {exc}'
        self.preview_title.setText(f'预览 · {rel_path}' if zh else f'Preview · {rel_path}')
        self.preview.setPlainText(content)
