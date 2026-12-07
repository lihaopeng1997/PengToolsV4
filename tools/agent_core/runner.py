"""Pure-Python multi-turn runner shared by application Agent hosts.

This module intentionally knows nothing about Qt, sockets, database drivers,
or filesystem access. A model adapter and a closed tool registry are injected
by the selected host. The runner owns only orchestration:
messages are paired by ``tool_call_id``, a completed call is idempotent within
one run, and cancellation closes the run so callbacks/results that arrive
later cannot mutate it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import json
import logging
import math
import time
import uuid
from typing import Any, Callable

from tools.agent_diag import log_agent_event
from tools.app_logging import get_logger, log_failure
from .budget import Budget, BudgetExceeded, BudgetLimits
from .context import ContextPlanner
from .contracts import (
    AgentEvent,
    AgentEventEmitter,
    AgentEventType,
    AgentRunResult,
    AgentStatus,
    AgentTurn,
    AgentTurnRequest,
    CancellationToken,
    ModelDelta,
    ModelAdapter,
    RunContext,
    ToolCall,
    ToolRegistry,
    ToolResult,
    stable_json,
)
from .deadline import RunDeadlineToken
from .hooks import (
    BeforeTurnOutcome,
    DefaultHarnessHooks,
    HarnessHooks,
    HookDecision,
    LegacyCallbackHookAdapter,
    NoToolDecision,
    PostToolAction,
    TurnLoopSnapshot,
    VerifyOutcome,
    unfinished_work_announcement,
)
from .model_adapter import MalformedToolCallError, ModelDeadlineExceeded, ModelTransportError
from .request_budget import RequestInputLimitExceeded
from .streaming import ToolArgumentsError
from .text_protocol import has_text_tool_syntax, prepare_text_tool_calls, resolve_tool_alias, text_tool_argument_error

logger = get_logger(__name__)


_REPAIR_PARSE = (
    "上一条的工具调用格式无法识别，不能当作最终回答。"
    "请改用完整标记重新调用允许的工具："
    "<tool_call><function=工具名><parameter=参数名>参数值</parameter></function></tool_call>。"
    "不要输出无法解析的标签。"
)
_REPAIR_REJECTED = (
    "上一条调用了当前不允许的工具，不能当作最终回答。"
    "请只调用本轮允许的工具，并用完整标记重新发起调用。"
)
_TOOL_FAILURE_TEXT = {
    "parse_failed": "模型工具调用格式无法识别",
    "tool_rejected": "模型调用了不允许的工具",
    "empty_output": "模型没有输出内容",
}
_MAX_TOOL_FORMAT_RETRIES = 2


_INTERNAL_MALFORMED_DRAFT_MARKER = "<omitted_malformed_tool_call/>"
_INTERNAL_PLACEHOLDER_MARKERS = frozenset({
    _INTERNAL_MALFORMED_DRAFT_MARKER,
    "[工具调用格式异常，未解析成功]",
    "[空回复]",
})


def _bounded_assistant_draft(raw: str, *, head: int = 600, tail: int = 600) -> str:
    """Keep a bounded assistant draft so retry prompts preserve strict role alternation."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return _INTERNAL_MALFORMED_DRAFT_MARKER
    if len(cleaned) <= head + tail + 32:
        return cleaned
    omitted = len(cleaned) - head - tail
    return f"{cleaned[:head]}\n…（已省略中间 {omitted} 字）…\n{cleaned[-tail:]}"


# Identical consecutive read-only calls: remind on the 3rd, stop on the 5th.
_REPEAT_REMIND_AFTER = 2
_REPEAT_STOP_AFTER = 4
_REPEAT_REMINDER = (
    "This exact call was already made and its result is in the previous tool message. "
    "Do not repeat it; use that result and take the next step (for example read a specific file). "
    "相同调用已执行过，结果见上一条工具消息；请直接基于已有结果继续下一步。"
)

_REASONING_KINDS = frozenset(
    {
        "reasoning",
        "reasoning_delta",
        "model_reasoning_delta",
        "reasoning_content",
        "analysis",
        "analysis_delta",
        "thought",
        "thought_delta",
    }
)
_TEXT_KINDS = frozenset(
    {
        "text",
        "text_delta",
        "model_text_delta",
        "content",
        "content_delta",
        "output",
        "output_delta",
    }
)
_TOOL_DELTA_KINDS = frozenset(
    {
        "tool_call",
        "tool_call_delta",
        "function_call",
        "function_call_delta",
    }
)
_USAGE_KINDS = frozenset({"usage", "done", "turn_done", "complete", "completed"})
_CLARIFY_REASONS = frozenset({"clarify", "clarification", "needs_clarification"})
_LENGTH_REASONS = frozenset({"length", "max_tokens", "budget"})
def _as_turn(value: Any) -> AgentTurn:
    """Normalize a test double/adapter value without parsing free-form text."""

    if isinstance(value, AgentTurn):
        return value
    if isinstance(value, Mapping):
        return AgentTurn(
            text=str(value.get("text", value.get("content", "")) or ""),
            tool_calls=value.get("tool_calls", value.get("toolCalls", ())) or (),
            finish_reason=str(value.get("finish_reason", value.get("finishReason", "stop")) or "stop"),
            usage=value.get("usage", {}) or {},
            model_id=str(value.get("model_id", value.get("model", "")) or ""),
            response_complete=value.get("response_complete"),
        )
    raise TypeError("model adapter returned an unsupported turn")


def _definition_name(item: Any) -> str:
    if not isinstance(item, Mapping):
        return ""
    name = item.get("name")
    if name:
        return str(name)
    function = item.get("function")
    if isinstance(function, Mapping) and function.get("name"):
        return str(function["name"])
    return ""


def _tool_format_feedback(
    error: MalformedToolCallError,
    allowed_names: set[str],
    *,
    extra_hint: str = "",
) -> tuple[dict, str]:
    finish_reason = error.finish_reason
    known_finish = {"length", "stop", "tool_calls", "function_call", "max_tokens", "content_filter"}
    tool_name = error.tool_name if error.tool_name in allowed_names else None
    argument_bytes = error.argument_bytes
    reason = error.reason
    if reason == "tool_argument_bytes":
        feedback = "本机工具参数达到字节上限，超长部分被截断。请缩小单次调用的参数。"
    elif finish_reason in {"length", "max_tokens"}:
        reason = "output_length"
        feedback = "模型输出达到长度上限，本次工具调用被截断。请缩小单次调用的参数。"
    elif reason == "missing_terminal":
        feedback = "本次工具响应没有收到可用于执行的结束信号。请重发完整的一批调用。"
    elif (argument_bytes or 0) > 6144:
        reason = "large_tool_arguments"
        feedback = "未收到明确长度终止信号，可能存在超长截断或引号未转义。请缩小单次调用参数体积。"
    elif reason == "missing_tool_name":
        feedback = "本次工具调用缺少工具名称。请提供已登记的完整工具名。"
    else:
        feedback = "本次工具参数无法解析为完整的 JSON 对象。"
    if extra_hint:
        feedback += str(extra_hint)
    return {
        "failure_kind": reason,
        "finish_reason": finish_reason if finish_reason in known_finish else None,
        "length_signaled": finish_reason in {"length", "max_tokens"},
        "tool_name": tool_name,
        "argument_bytes": argument_bytes,
        "stage": error.stage,
    }, feedback + "这批工具尚未执行。请严格转义 JSON 并重发当前调用，保留此前已完成的步骤。"


def _estimate_tokens(text: str) -> int:
    """A conservative fallback when a model adapter omits usage metadata."""

    if not text:
        return 0
    # Four bytes is a useful lower bound for common UTF-8 model output while
    # still keeping this fallback deterministic for fake adapters.
    return max(1, math.ceil(len(text.encode("utf-8", errors="replace")) / 4))


def _safe_error(prefix: str, error: BaseException | None = None) -> str:
    """Return a non-secret protocol error.

    Exception text can contain SQL literals, connection addresses, or
    credentials.  The Agent result and event journal therefore carry only a
    stable code; the original exception is intentionally not serialized.
    """

    if error is None:
        return prefix
    return f"{prefix}:{type(error).__name__}"


class AgentRunner:
    """Drive one read-only Agent run using injected model and tool objects.

    ``run`` is synchronous by design so a host can place it in its own worker
    thread.  The injected adapter is responsible for real streaming and for
    honoring the cancellation token.  ``on_event`` is called for every event
    while the run is open; callback failures are isolated from the runner.
    """

    def __init__(
        self,
        model_adapter: ModelAdapter | None = None,
        tool_registry: ToolRegistry | None = None,
        *,
        model: ModelAdapter | None = None,
        tools: ToolRegistry | None = None,
        system_prompt: str = "",
        budget: Budget | None = None,
        budget_limits: BudgetLimits | Mapping[str, Any] | None = None,
        cancellation: CancellationToken | None = None,
        on_event: Callable[[AgentEvent], None] | None = None,
        event_sink: Callable[[AgentEvent], None] | None = None,
        is_query_tool: Callable[[ToolCall], bool] | None = None,
        is_repeatable_tool: Callable[[ToolCall], bool] | None = None,
        authorize_tool_batch: Callable[[Sequence[ToolCall], RunContext, CancellationToken], bool] | None = None,
        context_planner: ContextPlanner | None = None,
        answer_validator: Callable[[str], str | None] | None = None,
        delivery_check: Callable[[Sequence[ToolResult]], tuple[bool, str]] | None = None,
        hooks: HarnessHooks | None = None,
        trajectory_recorder: Any = None,
    ) -> None:
        self.model_adapter = model_adapter or model
        self.tool_registry = tool_registry or tools
        self.system_prompt = str(system_prompt)
        self.default_budget = budget
        self.budget_limits = budget_limits
        self.cancellation = cancellation or CancellationToken()
        self.on_event = on_event or event_sink
        reg_is_query = getattr(self.tool_registry, "is_query", None)
        reg_is_repeatable = getattr(self.tool_registry, "is_repeatable", None)
        self.is_query_tool = is_query_tool or (reg_is_query if callable(reg_is_query) else (lambda _call: False))
        self.is_repeatable_tool = (
            is_repeatable_tool
            or (reg_is_repeatable if callable(reg_is_repeatable) else (lambda _call: False))
        )
        self.authorize_tool_batch = authorize_tool_batch
        self.context_planner = context_planner
        self.answer_validator = answer_validator
        self.delivery_check = delivery_check
        self.hooks = hooks
        self.trajectory_recorder = trajectory_recorder

    def cancel(self, reason: str = "cancelled") -> None:
        """Request one-way cancellation of the currently associated run."""

        self.cancellation.cancel(reason)

    def _new_budget(self, override: Budget | None) -> Budget:
        if override is not None:
            return override
        if self.default_budget is not None:
            return self.default_budget
        return Budget(self.budget_limits)

    def _new_tool_failure_guard(self):
        """Optional host policy, with state scoped to this run."""
        return None

    def _final_query_answer(self, question, text, results, verification):
        return text

    def _tool_definitions(self) -> tuple[tuple[Mapping[str, Any], ...], set[str], bool]:
        registry = self.tool_registry
        if registry is None:
            raise RuntimeError("tool registry is not configured")
        method = getattr(registry, "definitions", None)
        if not callable(method):
            # Keep the injected protocol permissive for tiny test doubles, but
            # do not claim a closed set if no declaration was supplied.
            return (), set(), False
        raw = method()
        if raw is None:
            return (), set(), True
        if isinstance(raw, Mapping):
            raw_items = tuple(raw.values())
        else:
            raw_items = tuple(raw)
        definitions = tuple(item for item in raw_items if isinstance(item, Mapping))
        names = {_definition_name(item) for item in definitions}
        names.discard("")
        return definitions, names, True

    def run(
        self,
        context: RunContext | str,
        user_message: str | RunContext | None = None,
        *,
        messages: Sequence[Mapping[str, Any]] | None = None,
        initial_messages: Sequence[Mapping[str, Any]] | None = None,
        system_prompt: str | None = None,
        cancellation: CancellationToken | None = None,
        budget: Budget | None = None,
        on_event: Callable[[AgentEvent], None] | None = None,
    ) -> AgentRunResult:
        """Run until a final answer, clarification, stop, failure, or limit.

        ``run(context, question)`` is the canonical form.  The reversed
        ``run(question, context)`` form is accepted for small host adapters so
        a contract migration does not create an accidental second runner.
        """

        def looks_like_context(value: Any) -> bool:
            return all(hasattr(value, name) for name in ("run_id", "tab_id", "model_config_id", "as_dict"))

        if isinstance(context, str) and looks_like_context(user_message):
            context, user_message = user_message, context
        if not looks_like_context(context):
            raise TypeError("context must be a RunContext")
        if user_message is not None and not isinstance(user_message, str):
            raise TypeError("user_message must be a string")
        if self.model_adapter is None:
            raise RuntimeError("model adapter is not configured")

        # Optional host capability.  Capture it once at the start of this
        # logical run so a stale batch can never be redirected to a newer
        # registry epoch.  Generic registries without this capability keep
        # their existing behavior.
        commit_tool_batch = None
        try:
            begin_tool_commit = getattr(self.tool_registry, "begin_tool_commit", None)
            if callable(begin_tool_commit):
                candidate = begin_tool_commit(context)
                if callable(candidate):
                    commit_tool_batch = candidate
        except Exception:
            disable = getattr(self.tool_registry, "disable_evidence", None)
            if callable(disable):
                try:
                    disable(context)
                except Exception as exc:
                    log_failure(logger, 'TOOL_EVIDENCE_DISABLE_FAILED', exc, level=logging.WARNING)

        def disable_tool_evidence() -> None:
            nonlocal commit_tool_batch
            capability = commit_tool_batch
            commit_tool_batch = None
            disable_bound = getattr(capability, "disable_evidence", None)
            if callable(disable_bound):
                try:
                    disable_bound()
                    return
                except Exception as exc:
                    logger.debug('TOOL_EVIDENCE_DISABLE_FAILED: %s', type(exc).__name__)
            disable = getattr(self.tool_registry, "disable_evidence", None)
            if callable(disable):
                try:
                    disable(context)
                except Exception as exc:
                    log_failure(logger, 'TOOL_EVIDENCE_DISABLE_FAILED', exc, level=logging.WARNING)

        parent_token = cancellation or self.cancellation
        self.cancellation = parent_token
        run_budget = self._new_budget(budget)
        token = RunDeadlineToken(
            parent_token,
            max_duration_s=run_budget.limits.max_duration_s,
        )
        tool_failure_guard = self._new_tool_failure_guard()
        final_answer_override = (
            self._final_query_answer
            if type(self)._final_query_answer is not AgentRunner._final_query_answer
            else None
        )
        effective_hooks = LegacyCallbackHookAdapter(
            delegate=self.hooks,
            answer_validator=self.answer_validator,
            delivery_check=self.delivery_check,
            final_query_answer=final_answer_override,
        )
        source_messages = messages if messages is not None else initial_messages
        private_history = any("reasoning_content" in item for item in (source_messages or ()))
        # Private continuation belongs only to an adapter. Reject it at the
        # public boundary and exclude it even from the terminal transcript.
        working_messages: list[dict[str, Any]] = deepcopy([
            {key: value for key, value in item.items() if key != "reasoning_content"}
            for item in (source_messages or ())
        ])
        question = user_message or ""
        transient_msg_ids: set[int] = set()
        repair_msg_ids: set[int] = set()

        def append_transient(role: str, content: str, *, is_repair: bool = False) -> None:
            msg = {"role": role, "content": content}
            transient_msg_ids.add(id(msg))
            if is_repair:
                repair_msg_ids.add(id(msg))
            working_messages.append(msg)

        def clear_repair_transients() -> None:
            if not repair_msg_ids:
                return
            working_messages[:] = [m for m in working_messages if id(m) not in repair_msg_ids]
            transient_msg_ids.difference_update(repair_msg_ids)
            repair_msg_ids.clear()

        def public_history() -> tuple[dict[str, Any], ...]:
            return tuple(item for item in working_messages if id(item) not in transient_msg_ids)

        if question and not (
            working_messages
            and working_messages[-1].get("role") == "user"
            and working_messages[-1].get("content") == question
        ):
            working_messages.append({"role": "user", "content": question})

        emitted: list[AgentEvent] = []
        tool_results: list[ToolResult] = []
        verified_query_ids: list[str] = []
        delivery_retry = False
        call_cache: dict[str, tuple[tuple[str, str], ToolResult]] = {}
        recent_repeatable_calls: list[str] = []
        all_displayed_text: list[str] = []
        closed = False
        terminal_status: AgentStatus | None = None
        terminal_text = ""
        terminal_error: str | None = None
        terminal_failure_reason: str | None = None
        terminal_kind_value = ""
        active_tool_calls: tuple[ToolCall, ...] | None = None
        paired_tool_call_indexes: set[int] = set()

        def append_unstarted_tool_pairs() -> None:
            """Close only the tool-call batch appended by this runner."""

            if active_tool_calls is None:
                return
            for index, call in enumerate(active_tool_calls):
                if index in paired_tool_call_indexes:
                    continue
                result = ToolResult(
                    ok=False,
                    code="NOT_STARTED",
                    data={"message": "此工具调用未启动，本轮已提前结束"},
                    query_id=None,
                )
                working_messages.append(result.as_model_message(call.call_id))
                paired_tool_call_indexes.add(index)

        def append_tool_result_pair(
            call: ToolCall,
            result: ToolResult,
            index: int,
            *,
            message: Mapping[str, Any] | None = None,
        ) -> None:
            if index in paired_tool_call_indexes:
                return
            working_messages.append(
                message if isinstance(message, dict) else result.as_model_message(call.call_id)
            )
            paired_tool_call_indexes.add(index)

        def query_owner_state() -> str:
            check = getattr(self.tool_registry, "query_owner_state", None)
            if not callable(check):
                return "idle"
            try:
                state = check(context)
            except Exception:
                return "failed"
            return state if state in {"idle", "pending", "failed"} else "failed"

        def query_owner_payload(state: str) -> dict[str, Any]:
            if state == "pending":
                return {
                    "context_status": "deferred",
                    "query_worker_pending": True,
                    "query_worker_status": "pending",
                }
            if state == "failed":
                return {
                    "context_status": "deferred",
                    "query_worker_pending": False,
                    "query_worker_status": "unverified",
                }
            return {}

        external_sink = on_event or self.on_event
        diagnostic_started = time.monotonic()
        sink_failure_logged = False
        from .token_estimator import TokenSpeedTracker
        speed_tracker = TokenSpeedTracker(estimator=getattr(self.context_planner, "estimator", None))

        def record_event(event: AgentEvent) -> None:
            nonlocal sink_failure_logged
            emitted.append(event)
            # Stream text and tool payloads stay out of the diagnostic file.
            if event.event_type not in {"model_text_delta", "model_reasoning_delta", "budget", "tool_call"}:
                info = event.payload
                log_agent_event(
                    event.event_type, run_id=context.run_id, domain=getattr(context, 'domain', 'generic'),
                    sequence=event.sequence, turn_index=info.get('turn_index'),
                    tool=info.get('tool_name') or info.get('name'), ok=info.get('ok'), code=info.get('code'),
                    status=info.get('status'), reason=info.get('error'), verified=info.get('verified'),
                    failure_kind=info.get('failure_kind'), stage=info.get('stage'),
                    finish_reason=info.get('finish_reason'), argument_bytes=info.get('argument_bytes'),
                    retry=info.get('retry'), completed_steps=info.get('completed_steps'),
                    dispatched=info.get('dispatched'), will_retry=info.get('will_retry'),
                    length_signaled=info.get('length_signaled'),
                    failure_stage=info.get('failure_stage'), first_error_code=info.get('first_error_code'),
                    elapsed_ms=int((time.monotonic() - diagnostic_started) * 1000),
                )
            if external_sink is not None:
                try:
                    external_sink(event)
                except Exception as exc:
                    # A UI subscriber cannot make the model/tool worker fail.
                    if not sink_failure_logged:
                        sink_failure_logged = True
                        log_failure(logger, 'EVENT_SINK_FAILED', exc, level=logging.WARNING)

        emitter = AgentEventEmitter(context.run_id, context.tab_id, record_event)

        def emit(event_type: str | AgentEventType, payload: Mapping[str, Any] | None = None) -> AgentEvent | None:
            if closed:
                return None
            return emitter.emit(event_type, payload)

        def budget_payload() -> dict[str, Any]:
            return run_budget.as_dict()

        def query_verification(*, answer_complete: bool = True) -> dict[str, Any]:
            query_ids = list(dict.fromkeys(verified_query_ids))
            status = "verified" if query_ids else "unverified"
            if tool_failure_guard is not None:
                status = tool_failure_guard.verification_status(query_ids)
                if status == "verified" and not answer_complete:
                    status = "evidence"
            return {
                "query_ids": query_ids,
                "evidence_ids": [result.evidence_id for result in tool_results if result.evidence_id],
                "verified": status == "verified",
                "verification_status": status,
            }

        def finish(
            status: AgentStatus,
            *,
            text: str = "",
            error: str | None = None,
            event_type: AgentEventType | None = None,
            payload: Mapping[str, Any] | None = None,
            failure_reason: str | None = None,
            terminal_kind: str = "",
        ) -> AgentRunResult:
            nonlocal closed, terminal_status, terminal_text, terminal_error, terminal_failure_reason, terminal_kind_value
            if closed:
                return AgentRunResult(
                    status=terminal_status or status,
                    final_text=terminal_text,
                    events=tuple(emitted),
                    messages=public_history(),
                    tool_results=tuple(tool_results),
                    error=terminal_error,
                    budget=budget_payload(),
                    failure_reason=terminal_failure_reason,
                    terminal_kind=terminal_kind_value,
                )
            append_unstarted_tool_pairs()
            terminal_status = status
            terminal_text = text
            terminal_error = error
            terminal_failure_reason = failure_reason or None
            terminal_kind_value = str(terminal_kind or failure_reason or status.value)
            final_payload: dict[str, Any] = {
                "status": status.value,
                "terminal_kind": terminal_kind_value,
                "text": text,
                "error": error,
                "budget": budget_payload(),
            }
            if payload:
                final_payload.update(dict(payload))
            final_perf_stats = speed_tracker.finish_turn()
            if final_perf_stats is not None:
                final_payload["perf_stats"] = final_perf_stats
            if terminal_failure_reason:
                final_payload["failure_reason"] = terminal_failure_reason
            if event_type is not None:
                emitter.emit(event_type, final_payload)
            release_run = getattr(self.model_adapter, "release_run", None)
            if callable(release_run):
                try:
                    release_run(context)
                except Exception as exc:
                    # Private transport cleanup cannot change the terminal
                    # result or leak into the public event stream.
                    log_failure(logger, 'MODEL_RELEASE_RUN_FAILED', exc, level=logging.WARNING)
            token.close()
            closed = True
            return AgentRunResult(
                status=status,
                final_text=text,
                events=tuple(emitted),
                messages=public_history(),
                tool_results=tuple(tool_results),
                error=error,
                budget=budget_payload(),
                failure_reason=terminal_failure_reason,
                terminal_kind=terminal_kind_value,
            )

        def interrupted_response(text: str, finish_reason: str | None = None) -> AgentRunResult:
            return finish(
                AgentStatus.FAILED,
                text=text,
                error="MODEL_RESPONSE_INTERRUPTED",
                event_type=AgentEventType.FAILED,
                payload={
                    "code": "MODEL_RESPONSE_INTERRUPTED", "partial": True,
                    "finish_reason": finish_reason or None,
                    **query_verification(answer_complete=False),
                },
            )

        def cancellation_result() -> AgentRunResult:
            reason = token.reason or "cancelled"
            status = AgentStatus.TIMEOUT if "timeout" in reason.lower() else AgentStatus.CANCELLED
            worker_state = query_owner_state()
            worker_payload = query_owner_payload(worker_state)
            if worker_payload:
                emit(AgentEventType.BUDGET, worker_payload)
            return finish(
                status,
                text="".join(all_displayed_text),
                error=reason,
                event_type=AgentEventType.CANCELLED,
                payload={"reason": reason, "partial": True, **worker_payload},
            )

        def budget_result(reason: str | None = None, *, extra_payload: Mapping[str, Any] | None = None) -> AgentRunResult:
            actual_reason = reason or run_budget.exhausted_reason() or "budget"
            status = AgentStatus.TIMEOUT if actual_reason == "time" else AgentStatus.BUDGET_EXHAUSTED
            payload: dict[str, Any] = {"reason": actual_reason, "partial": True}
            if extra_payload:
                payload.update(dict(extra_payload))
            return finish(
                status,
                text="".join(all_displayed_text),
                error=actual_reason,
                event_type=AgentEventType.BUDGET_EXHAUSTED,
                payload=payload,
            )

        def defer_for_query_owner(state: str) -> AgentRunResult:
            payload = query_owner_payload(state)
            payload["reason"] = "query_owner_pending" if state == "pending" else "query_owner_unverified"
            emit(AgentEventType.BUDGET, payload)
            if token.is_cancelled():
                return cancellation_result()
            return budget_result(payload["reason"], extra_payload=payload)

        # Capturing definitions before the first model request keeps a broken
        # registry from causing a request that could never execute safely.
        try:
            definitions, allowed_names, enforce_closed_set = self._tool_definitions()
        except Exception as error:
            if not token.is_cancelled():
                log_failure(logger, 'TOOL_DEFINITIONS_FAILED', error)
            emit(AgentEventType.RUN_STARTED, {"status": AgentStatus.PREPARING.value, "context": context.as_dict()})
            return finish(
                AgentStatus.FAILED,
                error=_safe_error("TOOL_DEFINITIONS_FAILED", error),
                event_type=AgentEventType.FAILED,
            )

        emit(AgentEventType.RUN_STARTED, {
            "status": AgentStatus.PREPARING.value,
            "context": context.as_dict(),
        })

        if private_history:
            return finish(
                AgentStatus.FAILED,
                error="PRIVATE_REASONING_HISTORY",
                event_type=AgentEventType.FAILED,
            )

        try:
            unfinished_continuations = 0
            tool_format_repairs = 0
            context_overflow_retries = 0
            announcement_continuations = 0
            total_announcement_continuations = 0
            tool_calls_executed_in_run = 0

            def repair_tool_format(
                error: MalformedToolCallError,
                turn_index: int,
                *,
                raw_draft: str = "",
            ) -> dict:
                nonlocal tool_format_repairs
                try:
                    extra_hint = str(effective_hooks.format_repair_hint(error, frozenset(allowed_names)) or "")
                except Exception:
                    extra_hint = ""
                details, feedback = _tool_format_feedback(error, allowed_names, extra_hint=extra_hint)
                will_retry = tool_format_repairs < _MAX_TOOL_FORMAT_RETRIES
                if will_retry:
                    tool_format_repairs += 1
                    append_transient("assistant", _bounded_assistant_draft(raw_draft), is_repair=True)
                    append_transient("user", feedback + "（请勿复述占位标记，直接重新调用工具或给出真实回答。）", is_repair=True)
                details.update(
                    code="MODEL_FAILED", turn_index=turn_index, retry=tool_format_repairs,
                    completed_steps=sum(result.ok for result in tool_results),
                    dispatched=False, will_retry=will_retry,
                )
                emit("tool_format_error", details)
                return details

            for turn_index in range(run_budget.limits.max_model_turns):
                if closed:
                    break
                if token.is_cancelled():
                    return cancellation_result()

                before = effective_hooks.before_turn(turn_index, context)
                if isinstance(before, BeforeTurnOutcome) and before.defer_reason:
                    if before.payload:
                        emit(AgentEventType.BUDGET, before.payload)
                    if token.is_cancelled():
                        return cancellation_result()
                    return budget_result(before.defer_reason, extra_payload=before.payload)
                if isinstance(before, str) and before.strip():
                    if token.is_cancelled():
                        return cancellation_result()
                    return budget_result(before.strip())

                owner_state = query_owner_state()
                if owner_state != "idle":
                    return defer_for_query_owner(owner_state)

                reason = run_budget.exhausted_reason()
                if reason is not None:
                    return budget_result(reason)

                input_repr = self.system_prompt if system_prompt is None else str(system_prompt)
                output_limit = run_budget.limits.max_output_tokens
                remaining_output = (
                    None if output_limit is None else max(0, output_limit - run_budget.output_tokens)
                )
                if remaining_output == 0:
                    return budget_result("output_tokens")
                selected_output = getattr(getattr(self.model_adapter, "snapshot", None), "max_tokens", None)
                if type(selected_output) is int and selected_output > 0:
                    remaining_output = (
                        selected_output if remaining_output is None
                        else min(remaining_output, selected_output)
                    )
                # Plan only at a completed turn boundary. Tools and confirmation
                # have finished synchronously before control can reach here.
                # Pruning the request must never erase the canonical transcript.
                max_request_bytes = None
                last_plan_estimate_tokens = 0
                last_plan = None
                if self.context_planner is not None:
                    plan = self.context_planner.plan(
                        system_prompt=input_repr,
                        messages=working_messages,
                        tools=definitions,
                    )
                    last_plan = plan
                    last_plan_estimate_tokens = int(getattr(plan.estimate, "tokens", 0) or 0)
                    log_agent_event('context_plan', run_id=context.run_id,
                                    status=plan.status, reason=plan.reason,
                                    input_estimate=plan.estimate.tokens,
                                    limit_bytes=plan.max_request_bytes,
                                    messages_kept=plan.messages_kept,
                                    messages_dropped=plan.messages_dropped)
                    budget_event_payload: dict[str, Any] = {
                        "context_status": plan.status,
                        "estimate_kind": plan.estimate.kind,
                        "input_estimate": plan.estimate.tokens,
                        "context_window_known": plan.window_known,
                        "output_reserve": plan.output_reserve_tokens,
                        "messages_kept": plan.messages_kept,
                        "messages_dropped": plan.messages_dropped,
                        "reason": plan.reason,
                    }
                    if (
                        plan.context_window_tokens is not None
                        or plan.instructions_tokens > 0
                        or plan.conversation_tokens > 0
                    ):
                        est_obj = getattr(self.context_planner, "estimator", None)
                        budget_event_payload.update({
                            "instructions_tokens": int(plan.instructions_tokens or 0),
                            "conversation_tokens": int(plan.conversation_tokens or 0),
                            "context_window_tokens": int(plan.context_window_tokens or 0),
                            "calibrated": bool(getattr(est_obj, "observations", 0) > 0),
                        })
                    emit(AgentEventType.BUDGET, budget_event_payload)
                    if plan.messages_dropped > 0:
                        emit(AgentEventType.CONTEXT_COMPACTED, {
                            "turn_index": turn_index,
                            "messages_kept": plan.messages_kept,
                            "messages_dropped": plan.messages_dropped,
                            "input_estimate": plan.estimate.tokens,
                            "reason": plan.reason,
                        })
                    if token.is_cancelled():
                        return cancellation_result()
                    if plan.status != "ready":
                        return budget_result(plan.reason or "context_budget")
                    model_messages = tuple(plan.messages)
                    max_request_bytes = plan.max_request_bytes
                    remaining_output = (
                        plan.output_reserve_tokens if remaining_output is None
                        else min(remaining_output, plan.output_reserve_tokens)
                    )
                    if remaining_output == 0:
                        return budget_result("output_tokens")
                else:
                    model_messages = tuple(deepcopy(working_messages))
                input_wire = input_repr + stable_json(model_messages) + stable_json(definitions)
                if not run_budget.add_input_chars(len(input_wire)):
                    return budget_result("input_chars")
                if not run_budget.add_bytes(input_wire):
                    return budget_result("bytes")
                try:
                    run_budget.reserve_model_turn()
                except BudgetExceeded as exhausted:
                    return budget_result(exhausted.reason)

                emit(
                    AgentEventType.TURN_STARTED,
                    {
                        "turn_index": turn_index,
                        "status": AgentStatus.MODEL_PENDING.value,
                        "budget": budget_payload(),
                    },
                )

                turn_text_parts: list[str] = []
                reasoning_parts: list[str] = []
                saw_text_delta = False
                streamed_output_tokens: int | None = None
                streamed_argument_bytes = 0
                turn_open = True
                last_perf_emit = 0.0

                def maybe_live_perf() -> dict[str, Any] | None:
                    nonlocal last_perf_emit
                    now = time.monotonic()
                    if now - last_perf_emit < 0.2:
                        return None
                    snap = speed_tracker.snapshot(live=True)
                    if snap is None:
                        return None
                    last_perf_emit = now
                    return {**snap, "live": True}

                def on_delta(raw_delta: Any) -> None:
                    nonlocal saw_text_delta, streamed_output_tokens, streamed_argument_bytes
                    if closed or not turn_open or token.is_cancelled():
                        return
                    if run_budget.exhausted_reason() in {"time", "bytes", "input_chars", "output_tokens"}:
                        return
                    try:
                        delta = ModelDelta.from_value(raw_delta)
                    except Exception as exc:
                        logger.debug('MODEL_DELTA_PARSE_FAILED: %s', type(exc).__name__)
                        return
                    kind = str(delta.kind or "text").strip().lower()
                    text = delta.text or ""
                    if kind in _REASONING_KINDS:
                        if not text or not run_budget.add_bytes(text):
                            return
                        reasoning_parts.append(text)
                        speed_tracker.note_delta(text, kind="reasoning")
                        delta_payload: dict[str, Any] = {"turn_index": turn_index, "text": text}
                        live_perf = maybe_live_perf()
                        if live_perf is not None:
                            delta_payload["perf_stats"] = live_perf
                        emit(AgentEventType.MODEL_REASONING_DELTA, delta_payload)
                        return
                    if kind in _TEXT_KINDS or kind == "":
                        if not text or not run_budget.add_bytes(text):
                            return
                        saw_text_delta = True
                        turn_text_parts.append(text)
                        all_displayed_text.append(text)
                        speed_tracker.note_delta(text, kind="text")
                        delta_payload = {"turn_index": turn_index, "text": text}
                        live_perf = maybe_live_perf()
                        if live_perf is not None:
                            delta_payload["perf_stats"] = live_perf
                        emit(AgentEventType.MODEL_TEXT_DELTA, delta_payload)
                        return
                    if kind in _TOOL_DELTA_KINDS:
                        # Tool-call fragments are deliberately buffered in the
                        # model adapter.  A partial JSON argument is never a
                        # runnable call.  The complete AgentTurn is the only
                        # boundary at which this runner schedules a tool.
                        if delta.arguments_delta:
                            speed_tracker.note_delta(delta.arguments_delta, kind="tool_args")
                            size = len(delta.arguments_delta.encode("utf-8", errors="replace"))
                            streamed_argument_bytes += size
                            run_budget.add_bytes(size)
                        return
                    if kind in _USAGE_KINDS and delta.usage:
                        speed_tracker.note_usage(delta.usage)
                        tokens = delta.usage.get("completion_tokens", delta.usage.get("output_tokens"))
                        if tokens is not None:
                            try:
                                # Usage frames are usually cumulative.  Keep
                                # the value until the turn completes and
                                # account for it exactly once below.
                                parsed_tokens = int(tokens)
                                streamed_output_tokens = max(
                                    parsed_tokens,
                                    streamed_output_tokens or 0,
                                )
                            except (TypeError, ValueError):
                                pass

                request = AgentTurnRequest(
                    context=context,
                    system_prompt=input_repr,
                    messages=model_messages,
                    tools=deepcopy(definitions),
                    turn_index=turn_index,
                    max_output_tokens=remaining_output,
                    max_request_bytes=max_request_bytes,
                )
                try:
                    turn_open = True
                    speed_tracker.begin_turn()
                    raw_turn = self.model_adapter.complete_turn(
                        request,
                        cancellation=token,
                        on_delta=on_delta,
                    )
                except RequestInputLimitExceeded as error:
                    turn_open = False
                    speed_tracker.finish_turn()
                    if token.is_cancelled():
                        return cancellation_result()
                    emit(AgentEventType.BUDGET, {
                        "request_budget_status": "blocked",
                        "measurement_kind": "serialized_request_utf8_bytes",
                        "local_byte_limit": error.limit_bytes,
                    })
                    return finish(
                        AgentStatus.BUDGET_EXHAUSTED,
                        text="".join(all_displayed_text),
                        error="final_request_input_bytes",
                        event_type=AgentEventType.BUDGET_EXHAUSTED,
                        payload={"reason": "final_request_input_bytes", "partial": True},
                    )
                except Exception as error:
                    turn_open = False
                    speed_tracker.finish_turn(
                        usage=getattr(error, "usage", None),
                        streamed_usage_tokens=streamed_output_tokens,
                        fallback_text="".join(turn_text_parts),
                        fallback_reasoning="".join(reasoning_parts),
                        fallback_tool_args_bytes=streamed_argument_bytes,
                    )
                    if token.is_cancelled():
                        return cancellation_result()
                    if (isinstance(error, ModelTransportError) and not isinstance(error, ModelDeadlineExceeded)
                            and turn_text_parts):
                        return interrupted_response("".join(turn_text_parts))
                    if isinstance(error, ModelTransportError) and self.context_planner is not None and context_overflow_retries < 4:
                        from .token_estimator import is_context_overflow_hint, parse_context_length_from_error
                        gw_hint = str(getattr(error, "gateway_hint", "") or "")
                        if is_context_overflow_hint(getattr(error, "status_code", None), str(error), gw_hint):
                            parsed_limit = parse_context_length_from_error(f"{error} {gw_hint}")
                            downshift_fn = getattr(self.context_planner, "downshift_context_window", None)
                            if callable(downshift_fn):
                                current_win = (
                                    getattr(last_plan, "context_window_tokens", None)
                                    or getattr(getattr(self.context_planner, "limits", None), "context_window_tokens", None)
                                    or getattr(getattr(self.context_planner, "limits", None), "input_token_limit", 65_536)
                                )
                                target_win = parsed_limit if parsed_limit else max(8_192, int(current_win * 0.5))
                                if downshift_fn(target_win):
                                    context_overflow_retries += 1
                                    log_agent_event(
                                        'context_window_downshift',
                                        run_id=context.run_id,
                                        turn_index=turn_index,
                                        retry=context_overflow_retries,
                                        input_estimate=last_plan_estimate_tokens,
                                        limit_bytes=target_win,
                                    )
                                    continue
                    details = None
                    if isinstance(error, MalformedToolCallError):
                        argument_bytes = max(error.argument_bytes or 0, streamed_argument_bytes)
                        run_budget.add_bytes(argument_bytes - streamed_argument_bytes)
                        usage = error.usage.get("completion_tokens", error.usage.get("output_tokens"))
                        if type(usage) is not int or usage < 0:
                            usage = streamed_output_tokens
                        if usage is None:
                            output_bytes = argument_bytes + len("".join(turn_text_parts + reasoning_parts).encode(
                                "utf-8", errors="replace",
                            ))
                            usage = math.ceil(output_bytes / 4)
                        run_budget.add_output_tokens(usage)
                        reason = run_budget.exhausted_reason()
                        if reason in {"time", "bytes", "input_chars", "output_tokens"}:
                            return budget_result(reason)
                        details = repair_tool_format(error, turn_index, raw_draft="".join(turn_text_parts))
                        if details["will_retry"]:
                            continue
                    elif isinstance(error, ModelTransportError):
                        status_code = getattr(error, "status_code", None)
                        gw_hint = str(getattr(error, "gateway_hint", "") or "").strip()
                        if not gw_hint:
                            raw_msg = str(error or "").strip()
                            gw_hint = raw_msg.split(":", 1)[1].strip() if ":" in raw_msg else raw_msg
                        details = {
                            "status_code": status_code,
                            "transport_detail": gw_hint[:240],
                        }
                    log_failure(logger, 'MODEL_FAILED', error)
                    return finish(
                        AgentStatus.FAILED,
                        text="".join(all_displayed_text),
                        error=_safe_error("MODEL_FAILED", error),
                        event_type=AgentEventType.FAILED,
                        payload=details,
                    )
                finally:
                    # An adapter that schedules a callback after returning
                    # cannot append to this completed turn.
                    turn_open = False

                if token.is_cancelled():
                    return cancellation_result()
                if run_budget.exhausted_reason() == "time":
                    return budget_result("time")

                try:
                    turn = _as_turn(raw_turn)
                except Exception as error:
                    if not token.is_cancelled():
                        log_failure(logger, 'MODEL_TURN_INVALID', error)
                    return finish(
                        AgentStatus.FAILED,
                        text="".join(all_displayed_text),
                        error=_safe_error("MODEL_TURN_INVALID", error),
                        event_type=AgentEventType.FAILED,
                    )

                complete_text = turn.text or ""
                # Adapters often return the complete text for convenience even
                # after emitting every delta.  Use the deltas as the canonical
                # visible text in that case, preventing duplicate UI output.
                visible_text = "".join(turn_text_parts) if saw_text_delta else complete_text
                if not saw_text_delta and visible_text:
                    run_budget.add_bytes(visible_text)
                    all_displayed_text.append(visible_text)
                    # A text-only/non-streaming adapter has no incremental
                    # callback to show.  Publish one explicitly marked
                    # fallback event so an intermediate tool-turn response is
                    # visible without pretending that it was streamed.
                    emit(
                        AgentEventType.MODEL_TEXT_DELTA,
                        {"turn_index": turn_index, "text": visible_text, "streamed": False},
                    )
                usage_tokens = turn.usage.get("completion_tokens", turn.usage.get("output_tokens"))
                if usage_tokens is not None:
                    try:
                        run_budget.add_output_tokens(int(usage_tokens))
                    except (TypeError, ValueError):
                        pass
                elif streamed_output_tokens is not None:
                    run_budget.add_output_tokens(streamed_output_tokens)
                elif visible_text:
                    run_budget.add_output_tokens(_estimate_tokens(visible_text))
                speed_tracker.finish_turn(
                    usage=turn.usage,
                    streamed_usage_tokens=streamed_output_tokens,
                    fallback_text=visible_text or complete_text,
                    fallback_reasoning="".join(reasoning_parts),
                    fallback_tool_args_bytes=streamed_argument_bytes,
                )

                # Online calibration of WeightedCharTokenEstimator using gateway prompt_tokens.
                prompt_tokens = turn.usage.get("prompt_tokens", turn.usage.get("input_tokens"))
                if (
                    self.context_planner is not None
                    and last_plan_estimate_tokens > 0
                    and prompt_tokens is not None
                ):
                    est_obj = getattr(self.context_planner, "estimator", None)
                    calibrator = getattr(est_obj, "calibrate", None)
                    if callable(calibrator):
                        try:
                            actual_pt = int(prompt_tokens)
                            calibrator(last_plan_estimate_tokens, actual_pt)
                            if actual_pt > 0 and last_plan is not None and (
                                last_plan.context_window_tokens is not None
                                or last_plan.instructions_tokens > 0
                                or last_plan.conversation_tokens > 0
                            ):
                                est_total = max(1, int(last_plan.instructions_tokens) + int(last_plan.conversation_tokens))
                                instr_real = min(actual_pt, max(0, int(round(actual_pt * (last_plan.instructions_tokens / est_total)))))
                                conv_real = max(0, actual_pt - instr_real)
                                emit(AgentEventType.BUDGET, {
                                    "context_status": last_plan.status,
                                    "estimate_kind": last_plan.estimate.kind,
                                    "input_estimate": actual_pt,
                                    "context_window_known": last_plan.window_known,
                                    "output_reserve": last_plan.output_reserve_tokens,
                                    "messages_kept": last_plan.messages_kept,
                                    "messages_dropped": last_plan.messages_dropped,
                                    "reason": last_plan.reason,
                                    "instructions_tokens": instr_real,
                                    "conversation_tokens": conv_real,
                                    "context_window_tokens": int(last_plan.context_window_tokens or 0),
                                    "calibrated": True,
                                    "actual_prompt_tokens": actual_pt,
                                })
                        except (TypeError, ValueError):
                            pass

                if run_budget.exhausted_reason() in {"bytes", "output_tokens", "input_chars"}:
                    return budget_result(run_budget.exhausted_reason())

                calls = tuple(turn.tool_calls)
                finish_reason = str(turn.finish_reason or "stop").strip().lower()
                source = complete_text or visible_text
                prepared, failure = None, None
                if not calls and enforce_closed_set:
                    if not has_text_tool_syntax(source) and has_text_tool_syntax(visible_text):
                        source = visible_text
                    prepared, failure = prepare_text_tool_calls(source, allowed_names, tool_schemas=definitions)
                incomplete_batch = (calls or prepared is not None or failure is not None) and (
                    turn.response_complete is False or finish_reason in {"length", "max_tokens", "content_filter"}
                )
                argument_error = text_tool_argument_error(prepared, self.model_adapter) if prepared else None
                if argument_error is not None or incomplete_batch:
                    error = MalformedToolCallError(
                        argument_error or ToolArgumentsError("incomplete or invalid tool batch", reason=(
                            "missing_terminal" if incomplete_batch else "invalid_arguments"
                        )), finish_reason=turn.finish_reason or None, stage="finalize",
                    )
                    details = repair_tool_format(error, turn_index, raw_draft=source)
                    if details["will_retry"]:
                        continue
                    return finish(
                        AgentStatus.FAILED, error=_safe_error("MODEL_FAILED", error),
                        event_type=AgentEventType.FAILED, terminal_kind="model_failed", payload=details,
                    )
                if not calls and enforce_closed_set:
                    if failure:
                        will_retry = tool_format_repairs < _MAX_TOOL_FORMAT_RETRIES
                        if will_retry:
                            tool_format_repairs += 1
                            append_transient("assistant", _bounded_assistant_draft(source), is_repair=True)
                            repair = _REPAIR_PARSE if failure == "parse_failed" else _REPAIR_REJECTED
                            append_transient("user", repair, is_repair=True)
                            emit("tool_format_error", {
                                "code": "MODEL_FAILED",
                                "failure_kind": failure,
                                "finish_reason": turn.finish_reason or None,
                                "turn_index": turn_index,
                                "retry": tool_format_repairs,
                                "completed_steps": sum(result.ok for result in tool_results),
                                "dispatched": False,
                                "will_retry": True,
                            })
                            continue
                        emit("tool_format_error", {
                            "code": "MODEL_FAILED",
                            "failure_kind": failure,
                            "finish_reason": turn.finish_reason or None,
                            "turn_index": turn_index,
                            "retry": tool_format_repairs,
                            "completed_steps": sum(result.ok for result in tool_results),
                            "dispatched": False,
                            "will_retry": False,
                        })
                        answer = _TOOL_FAILURE_TEXT.get(failure) or _TOOL_FAILURE_TEXT["parse_failed"]
                        return finish(
                            AgentStatus.FAILED,
                            text=answer,
                            error=failure.upper(),
                            event_type=AgentEventType.FAILED,
                            failure_reason=failure,
                            terminal_kind=failure,
                            payload={
                                "model_id": turn.model_id,
                                "reasoning_summary": "".join(reasoning_parts),
                                **query_verification(answer_complete=False),
                            },
                        )
                    if prepared:
                        calls = tuple(
                            ToolCall(
                                f"text-call-{uuid.uuid4().hex[:12]}",
                                str(item["name"]),
                                dict(item.get("arguments") or {}),
                            )
                            for item in prepared
                        )
                if not calls:
                    if finish_reason in _CLARIFY_REASONS:
                        if visible_text:
                            working_messages.append({"role": "assistant", "content": visible_text})
                        return finish(
                            AgentStatus.NEEDS_CLARIFICATION,
                            text=visible_text,
                            event_type=AgentEventType.NEEDS_CLARIFICATION,
                            terminal_kind="needs_clarification",
                            payload={"question": visible_text},
                        )
                    if finish_reason in _LENGTH_REASONS:
                        if visible_text:
                            working_messages.append({"role": "assistant", "content": visible_text})
                        return budget_result("output_tokens")
                    if finish_reason in {"cancelled", "canceled", "cancel"}:
                        return cancellation_result()
                    if finish_reason in {"tool_calls", "tool_call", "function_call"}:
                        return finish(
                            AgentStatus.FAILED,
                            text="".join(all_displayed_text),
                            error="TOOL_CALL_INCOMPLETE",
                            event_type=AgentEventType.FAILED,
                            terminal_kind="tool_call_incomplete",
                        )
                    if turn.response_complete is False or finish_reason == "content_filter":
                        return interrupted_response(visible_text, turn.finish_reason)

                    # Guard against weak models parroting internal retry placeholders as final answer.
                    if str(visible_text or "").strip() in _INTERNAL_PLACEHOLDER_MARKERS:
                        if unfinished_continuations < 2:
                            unfinished_continuations += 1
                            clear_repair_transients()
                            if working_messages and working_messages[-1].get("role") == "user":
                                append_transient("assistant", "(retrying answer)", is_repair=True)
                            append_transient(
                                "user",
                                "刚才的回复仅为内部占位符，请直接根据已读取的代码和工具结果给出完整回答，不要输出任何占位标记。",
                                is_repair=True,
                            )
                            continue
                        visible_text = ""

                    snapshot = TurnLoopSnapshot(
                        turn_index=turn_index,
                        question=question,
                        visible_text=visible_text,
                        complete_text=complete_text,
                        tools_executed_in_run=tool_calls_executed_in_run,
                        announcement_continuations=announcement_continuations,
                        total_announcement_continuations=total_announcement_continuations,
                        unfinished_continuations=unfinished_continuations,
                        tool_results=tuple(tool_results),
                        context=context,
                    )
                    no_tool = effective_hooks.on_no_tool_turn(turn, snapshot)
                    log_agent_event(
                        'turn_no_tool_decision',
                        run_id=context.run_id,
                        turn_index=turn_index,
                        text_chars=len(str(visible_text or "").strip()),
                        announced=bool(no_tool.payload.get("announced")),
                        tools_so_far=tool_calls_executed_in_run,
                        cont_count=announcement_continuations,
                    )
                    if no_tool.action == "continue_transient":
                        if no_tool.counter_kind == "announcement":
                            announcement_continuations += 1
                            total_announcement_continuations += 1
                        elif no_tool.counter_kind == "unfinished":
                            unfinished_continuations += 1
                        if no_tool.record_assistant_draft:
                            spoken = (
                                no_tool.annotated_text
                                if no_tool.annotated_text is not None
                                else (visible_text or complete_text)
                            )
                            if spoken:
                                working_messages.append({"role": "assistant", "content": spoken})
                        elif working_messages and working_messages[-1].get("role") == "user":
                            append_transient("assistant", "[空回复]")
                        append_transient("user", no_tool.feedback_prompt)
                        continue
                    if no_tool.action == "fail":
                        return finish(
                            AgentStatus.FAILED,
                            text=no_tool.annotated_text if no_tool.annotated_text is not None else visible_text,
                            error=no_tool.error_code or "INCOMPLETE_ANSWER",
                            event_type=AgentEventType.FAILED,
                            terminal_kind="incomplete_answer",
                            payload=no_tool.payload,
                        )
                    if no_tool.annotated_text is not None:
                        visible_text = no_tool.annotated_text
                    empty_failure = no_tool.failure_reason
                    verification = query_verification(answer_complete=not empty_failure)
                    outcome = effective_hooks.verify_completion(
                        visible_text,
                        tuple(tool_results),
                        context,
                        question=question,
                        verification=verification if not empty_failure else None,
                    )
                    if token.is_cancelled():
                        return cancellation_result()
                    if outcome.verification_updates:
                        verification.update(dict(outcome.verification_updates))
                    if not outcome.accepted:
                        if not delivery_retry:
                            delivery_retry = True
                            append_transient("assistant", _bounded_assistant_draft(visible_text))
                            append_transient("user", outcome.retry_feedback)
                            continue
                        err_code = outcome.error_code or "ARTIFACT_INCOMPLETE"
                        return finish(
                            AgentStatus.FAILED,
                            text=outcome.final_text or "",
                            error=err_code,
                            event_type=AgentEventType.FAILED,
                            terminal_kind=err_code.lower(),
                            payload={"code": err_code},
                        )
                    if outcome.final_text is not None:
                        visible_text = outcome.final_text
                    if visible_text:
                        working_messages.append({"role": "assistant", "content": visible_text})
                    if self.trajectory_recorder is not None and getattr(self.trajectory_recorder, "enabled", False):
                        try:
                            from .trajectory import build_turn_trajectory
                            cap = getattr(self.model_adapter, "capability", getattr(self.model_adapter, "effective_capability", "unknown"))
                            self.trajectory_recorder.record_turn(
                                build_turn_trajectory(
                                    run_id=context.run_id,
                                    turn_index=turn_index,
                                    protocol_mode=str(getattr(cap, "value", cap) or "unknown"),
                                    system_prompt=input_repr,
                                    token_estimate=last_plan_estimate_tokens or _estimate_tokens(visible_text),
                                    sse_frames=({"kind": "text", "text": visible_text},) if visible_text else (),
                                    parsed_tool_calls=(),
                                    tool_results_meta=(),
                                    hook_decisions=("verify_completion:accepted",),
                                    finish_reason=finish_reason,
                                )
                            )
                        except Exception:
                            pass
                    return finish(
                        AgentStatus.COMPLETED,
                        text=visible_text,
                        event_type=AgentEventType.FINAL,
                        failure_reason=empty_failure,
                        terminal_kind=empty_failure or "completed",
                        payload={
                            "model_id": turn.model_id,
                            "reasoning_summary": "".join(reasoning_parts),
                            **verification,
                        },
                    )

                # Resolve safe tool-name aliases for native tool calls too,
                # strictly bounded to this turn's allowed_names.
                if calls and enforce_closed_set:
                    normalized_calls = []
                    for call in calls:
                        if isinstance(call, ToolCall) and call.name and call.name not in allowed_names:
                            aliased = resolve_tool_alias(call.name, allowed_names)
                            if aliased:
                                call = ToolCall(call.call_id, aliased, dict(call.arguments))
                        normalized_calls.append(call)
                    calls = tuple(normalized_calls)

                # Model made real tool calls in this turn: reset consecutive
                # announcement / empty-output retry counters and purge transient
                # format-repair messages so recovered retries never poison later turns.
                clear_repair_transients()
                announcement_continuations = 0
                unfinished_continuations = 0
                tool_calls_executed_in_run += len(calls)

                # Validate all calls before executing the first one.  A single
                # unknown/conflicting request therefore cannot cause a partial
                # execution of a model turn.
                seen_turn: dict[str, tuple[str, str]] = {}
                validation_error: str | None = None
                for call in calls:
                    if not isinstance(call, ToolCall):
                        validation_error = "ARGUMENT_INVALID"
                        break
                    if not call.call_id or not call.name:
                        validation_error = "ARGUMENT_INVALID"
                        break
                    fingerprint = (call.name, call.argument_key)
                    previous = seen_turn.get(call.call_id)
                    if previous is not None and previous != fingerprint:
                        validation_error = "TOOL_CALL_CONFLICT"
                        break
                    previous_cached = call_cache.get(call.call_id)
                    if previous_cached is not None and previous_cached[0] != fingerprint:
                        validation_error = "TOOL_CALL_CONFLICT"
                        break
                    seen_turn[call.call_id] = fingerprint
                    if enforce_closed_set and call.name not in allowed_names:
                        validation_error = "POLICY_DENIED"
                        break
                if validation_error is not None:
                    status = AgentStatus.POLICY_BLOCKED if validation_error == "POLICY_DENIED" else AgentStatus.FAILED
                    return finish(
                        status,
                        text="".join(all_displayed_text),
                        error=validation_error,
                        event_type=AgentEventType.FAILED,
                        payload={"policy_blocked": status == AgentStatus.POLICY_BLOCKED},
                    )

                # Hosts may identify harmless read-only calls that can be
                # repeated without side effects.  The third identical
                # consecutive request is answered with a reminder instead of
                # being executed, which lets weaker models recover; only a
                # persistent loop (fifth identical request) stops the run.
                # Other calls break the streak, and the common runner stays
                # policy-neutral when no predicate is supplied.
                repeated_call = False
                reminder_call_ids: set[str] = set()
                for call in calls:
                    try:
                        repeatable = bool(self.is_repeatable_tool(call))
                    except Exception:
                        repeatable = False
                    if not repeatable:
                        recent_repeatable_calls.clear()
                        continue
                    fingerprint = stable_json({"name": call.name, "arguments": dict(call.arguments)})
                    repeat_count = 0
                    for previous in reversed(recent_repeatable_calls):
                        if previous != fingerprint:
                            break
                        repeat_count += 1
                    if repeat_count >= _REPEAT_STOP_AFTER:
                        repeated_call = True
                        break
                    if repeat_count >= _REPEAT_REMIND_AFTER:
                        reminder_call_ids.add(call.call_id)
                    recent_repeatable_calls.append(fingerprint)
                if repeated_call:
                    return finish(
                        AgentStatus.FAILED,
                        text="".join(all_displayed_text),
                        error="REPEATED_TOOL_CALL",
                        event_type=AgentEventType.FAILED,
                        payload={"loop_guard": True},
                    )

                if self.authorize_tool_batch is not None:
                    try:
                        authorized = self.authorize_tool_batch(calls, context, token)
                    except Exception as error:
                        if not token.is_cancelled():
                            log_failure(logger, 'TOOL_AUTHORIZATION_FAILED', error)
                        return finish(
                            AgentStatus.FAILED,
                            text="".join(all_displayed_text),
                            error=_safe_error("TOOL_AUTHORIZATION_FAILED", error),
                            event_type=AgentEventType.FAILED,
                        )
                    if token.is_cancelled():
                        return cancellation_result()
                    if not authorized:
                        return finish(
                            AgentStatus.CANCELLED,
                            text="".join(all_displayed_text),
                            error="USER_CANCELLED_PLAN",
                            event_type=AgentEventType.CANCELLED,
                            payload={"reason": "USER_CANCELLED_PLAN", "partial": True},
                        )

                # Prepare assistant.tool_calls lazily so control halts (e.g.
                # clarification or plan handoff) on the first call do not leave
                # dangling NOT_STARTED tool pairs in working_messages.
                stored_text = complete_text if calls and complete_text != visible_text else visible_text
                assistant_call_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": stored_text,
                    "tool_calls": [
                        {
                            "id": call.call_id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": stable_json(call.arguments),
                            },
                        }
                        for call in calls
                    ],
                }
                assistant_appended = False

                def ensure_assistant_tool_message() -> None:
                    nonlocal assistant_appended, active_tool_calls, paired_tool_call_indexes
                    if not assistant_appended:
                        working_messages.append(assistant_call_message)
                        active_tool_calls = calls
                        paired_tool_call_indexes = set()
                        assistant_appended = True

                batch_commit_records: list[dict[str, Any]] = []

                for call_index, call in enumerate(calls):
                    if token.is_cancelled():
                        return cancellation_result()
                    owner_state = query_owner_state()
                    if owner_state != "idle":
                        return defer_for_query_owner(owner_state)

                    pre_decision = effective_hooks.pre_tool_use(call, context)
                    if pre_decision.action == "halt_clarify":
                        emit(
                            AgentEventType.TOOL_CALL,
                            {"turn_index": turn_index, "call_id": call.call_id, "name": call.name, "arguments": dict(call.arguments)},
                        )
                        return finish(
                            AgentStatus.NEEDS_CLARIFICATION,
                            text=pre_decision.question,
                            event_type=AgentEventType.NEEDS_CLARIFICATION,
                            terminal_kind="needs_clarification",
                            payload={
                                "question": pre_decision.question,
                                "candidate_ids": list(pre_decision.candidate_ids),
                                "call_id": call.call_id,
                                **pre_decision.payload,
                            },
                        )
                    if pre_decision.action == "halt_plan":
                        emit(
                            AgentEventType.TOOL_CALL,
                            {"turn_index": turn_index, "call_id": call.call_id, "name": call.name, "arguments": dict(call.arguments)},
                        )
                        plan_payload = {
                            "plan_summary": pre_decision.plan_summary,
                            "plan_steps": list(pre_decision.plan_steps),
                            "call_id": call.call_id,
                            **pre_decision.payload,
                        }
                        emit(AgentEventType.PLAN_SUBMITTED, plan_payload)
                        return finish(
                            AgentStatus.COMPLETED,
                            text=pre_decision.plan_summary,
                            event_type=AgentEventType.FINAL,
                            terminal_kind="plan_submitted",
                            payload=plan_payload,
                        )
                    if pre_decision.action == "halt_policy_blocked":
                        return finish(
                            AgentStatus.POLICY_BLOCKED,
                            text="".join(all_displayed_text),
                            error=pre_decision.error_code or "POLICY_DENIED",
                            event_type=AgentEventType.FAILED,
                            terminal_kind="policy_blocked",
                            payload={"policy_blocked": True, **pre_decision.payload},
                        )
                    if pre_decision.action == "halt_cancelled":
                        code = pre_decision.error_code or "CANCELLED"
                        return finish(
                            AgentStatus.CANCELLED,
                            text="".join(all_displayed_text),
                            error=code,
                            event_type=AgentEventType.CANCELLED,
                            terminal_kind=code.lower(),
                            payload={"reason": code, "partial": True, **pre_decision.payload},
                        )

                    ensure_assistant_tool_message()
                    emit(
                        AgentEventType.TOOL_CALL,
                        {"turn_index": turn_index, "call_id": call.call_id, "name": call.name, "arguments": dict(call.arguments)},
                    )

                    if pre_decision.action == "deny_with_result":
                        denied_result = pre_decision.result or ToolResult(ok=False, code="POLICY_DENIED", data=None)
                        try:
                            run_budget.reserve_tool_call()
                        except BudgetExceeded as exhausted:
                            return budget_result(exhausted.reason)
                        call_cache[call.call_id] = ((call.name, call.argument_key), denied_result)
                        tool_results.append(denied_result)
                        message = denied_result.as_model_message(call.call_id)
                        append_tool_result_pair(call, denied_result, call_index, message=message)
                        run_budget.add_bytes(message["content"])
                        emit(AgentEventType.TOOL_RESULT, {
                            "turn_index": turn_index, "call_id": call.call_id, "name": call.name,
                            **denied_result.as_dict(), **denied_result.limits, "dispatched": False,
                        })
                        if token.is_cancelled():
                            return cancellation_result()
                        if pre_decision.payload.get("stop_run"):
                            stop_code = str(pre_decision.payload.get("stop_error") or denied_result.code or "TOOL_BLOCKED")
                            return finish(
                                AgentStatus.FAILED,
                                error=stop_code,
                                event_type=AgentEventType.FAILED,
                                terminal_kind=stop_code.lower(),
                                payload={"code": stop_code, **denied_result.limits},
                            )
                        reason = run_budget.exhausted_reason()
                        if reason in {"time", "bytes", "input_chars", "output_tokens"}:
                            return budget_result(reason)
                        continue

                    if call.call_id in reminder_call_ids:
                        reminder = ToolResult(ok=False, code="REPEATED_CALL", data={"message": _REPEAT_REMINDER})
                        append_tool_result_pair(call, reminder, call_index)
                        emit(
                            AgentEventType.TOOL_RESULT,
                            {"turn_index": turn_index, "call_id": call.call_id, "name": call.name, **reminder.as_dict()},
                        )
                        continue

                    cached = call_cache.get(call.call_id)
                    if cached is not None:
                        result = cached[1]
                        append_tool_result_pair(call, result, call_index)
                        emit(
                            AgentEventType.TOOL_RESULT,
                            {
                                "turn_index": turn_index,
                                "call_id": call.call_id,
                                "name": call.name,
                                "reused": True,
                                **result.as_dict(),
                            },
                        )
                        continue

                    blocked = tool_failure_guard.before_dispatch(call) if tool_failure_guard is not None else None
                    try:
                        run_budget.reserve_tool_call()
                        if blocked is None and self.is_query_tool(call):
                            run_budget.reserve_query()
                    except BudgetExceeded as exhausted:
                        return budget_result(exhausted.reason)

                    if blocked is not None:
                        result, stop = blocked
                        call_cache[call.call_id] = ((call.name, call.argument_key), result)
                        tool_results.append(result)
                        message = result.as_model_message(call.call_id)
                        append_tool_result_pair(call, result, call_index, message=message)
                        run_budget.add_bytes(message["content"])
                        emit(AgentEventType.TOOL_RESULT, {
                            "turn_index": turn_index, "call_id": call.call_id, "name": call.name,
                            **result.as_dict(), **result.limits, "dispatched": False,
                        })
                        if token.is_cancelled():
                            return cancellation_result()
                        if stop:
                            return finish(
                                AgentStatus.FAILED, error="REPEATED_QUERY_FAILURE", event_type=AgentEventType.FAILED,
                                payload={"code": "REPEATED_QUERY_FAILURE", **result.limits},
                            )
                        reason = run_budget.exhausted_reason()
                        if reason in {"time", "bytes", "input_chars", "output_tokens"}:
                            return budget_result(reason)
                        continue

                    emit(
                        AgentEventType.TOOL_STARTED,
                        {
                            "turn_index": turn_index,
                            "call_id": call.call_id,
                            "name": call.name,
                            "status": AgentStatus.TOOL_RUNNING.value,
                            "budget": budget_payload(),
                        },
                    )
                    try:
                        raw_result = self.tool_registry.execute(
                            call,
                            context=context,
                            cancellation=token,
                        )
                        result = ToolResult.from_value(raw_result)
                    except Exception as error:
                        if not token.is_cancelled():
                            log_failure(logger, 'TOOL_EXECUTION_FAILED', error, level=logging.WARNING)
                        result = ToolResult(ok=False, code="TOOL_FAILED", data=None)
                        tool_error = _safe_error("TOOL_EXECUTION_FAILED", error)
                    else:
                        tool_error = None

                    # A host hook can attest to a mutation already committed on
                    # disk. Still suppress late reads/queries, and end the run.
                    committed_mutation = effective_hooks.should_preserve_committed_result(call, result, context)
                    if token.is_cancelled() and not committed_mutation:
                        if not result.ok and result.code in {"TIMEOUT", "CANCELLED"}:
                            safe_result = ToolResult(
                                ok=False,
                                code=result.code,
                                query_id=result.query_id,
                            )
                            tool_results.append(safe_result)
                            append_tool_result_pair(call, safe_result, call_index)
                        else:
                            append_tool_result_pair(
                                call,
                                ToolResult(
                                    ok=False,
                                    code="CANCELLED",
                                    data={"message": "取消后到达的工具结果已抑制"},
                                    query_id=None,
                                ),
                                call_index,
                            )
                        return cancellation_result()
                    if tool_failure_guard is not None and self.is_query_tool(call):
                        try:
                            run_budget.check_time()
                        except BudgetExceeded:
                            append_tool_result_pair(
                                call, ToolResult(ok=False, code="TIMEOUT",
                                                 data={"message": "运行超时，已忽略迟到查询结果"}), call_index,
                            )
                            return budget_result("time", extra_payload=query_owner_payload(query_owner_state()))
                        tool_failure_guard.record(call, result)
                    failure_stage = result.limits.get("failure_stage")
                    call_cache[call.call_id] = ((call.name, call.argument_key), result)
                    if result.ok:
                        tool_format_repairs = 0
                    if result.ok or result.code:
                        tool_results.append(result)
                    if (
                        result.ok
                        and result.query_id
                        and self.is_query_tool(call)
                    ):
                        verified_query_ids.append(str(result.query_id))
                    result_message = result.as_model_message(call.call_id)
                    append_tool_result_pair(call, result, call_index, message=result_message)
                    if result.ok:
                        # This detached copy contains only the exact public
                        # message appended above; tool arguments and native
                        # result objects never cross the optional capability.
                        batch_commit_records.append({
                            "call_id": call.call_id,
                            "name": call.name,
                            "message": deepcopy(result_message),
                        })
                    result_wire = result_message.get("content", "")
                    run_budget.add_bytes(result_wire)
                    emit(
                        AgentEventType.TOOL_RESULT,
                        {
                            "turn_index": turn_index,
                            "call_id": call.call_id,
                            "name": call.name,
                            "reused": False,
                            "error": tool_error,
                            **result.as_dict(),
                            **({"failure_stage": failure_stage} if failure_stage else {}),
                        },
                    )
                    emit(AgentEventType.BUDGET, {"budget": budget_payload()})
                    post_action = effective_hooks.post_tool_use(call, result, context)
                    if post_action.action == "emit_plan":
                        emit(AgentEventType.PLAN_SUBMITTED, post_action.payload)
                    elif post_action.action == "halt_cancelled":
                        code = post_action.error_code or result.code or "CANCELLED"
                        return finish(
                            AgentStatus.CANCELLED,
                            error=code,
                            event_type=AgentEventType.CANCELLED,
                            terminal_kind=code.lower(),
                            payload={"code": code, "partial": True, **post_action.payload},
                        )
                    elif post_action.action == "halt_failed":
                        code = post_action.error_code or result.code or "TOOL_FAILED"
                        return finish(
                            AgentStatus.FAILED,
                            text=post_action.text,
                            error=code,
                            event_type=AgentEventType.FAILED,
                            terminal_kind=code.lower(),
                            payload={"code": code, **post_action.payload},
                        )
                    if token.is_cancelled():
                        return cancellation_result()
                    owner_state = query_owner_state()
                    if owner_state != "idle":
                        return defer_for_query_owner(owner_state)
                    if run_budget.exhausted_reason() in {"bytes", "time", "input_chars", "output_tokens"}:
                        return budget_result(run_budget.exhausted_reason())

                # Publish candidates only after every call in this batch has
                # a canonical result pair and the terminal gates still allow
                # the run to continue. Any earlier return discards this local
                # batch automatically.
                if paired_tool_call_indexes != set(range(len(calls))):
                    return finish(
                        AgentStatus.FAILED,
                        error="TOOL_BATCH_INCOMPLETE",
                        event_type=AgentEventType.FAILED,
                    )
                if token.is_cancelled():
                    return cancellation_result()
                owner_state = query_owner_state()
                if owner_state != "idle":
                    return defer_for_query_owner(owner_state)
                reason = run_budget.exhausted_reason()
                if reason is not None:
                    return budget_result(reason)
                if commit_tool_batch is not None and batch_commit_records:
                    try:
                        commit_tool_batch(tuple(batch_commit_records))
                    except Exception:
                        # Evidence is optional. A broken hook must not change
                        # the already paired canonical result or run outcome.
                        disable_tool_evidence()

                if self.trajectory_recorder is not None and getattr(self.trajectory_recorder, "enabled", False):
                    try:
                        from .trajectory import build_turn_trajectory
                        cap = getattr(self.model_adapter, "capability", getattr(self.model_adapter, "effective_capability", "unknown"))
                        self.trajectory_recorder.record_turn(
                            build_turn_trajectory(
                                run_id=context.run_id,
                                turn_index=turn_index,
                                protocol_mode=str(getattr(cap, "value", cap) or "unknown"),
                                system_prompt=input_repr,
                                token_estimate=last_plan_estimate_tokens or _estimate_tokens(visible_text),
                                sse_frames=({"kind": "text", "text": visible_text},) if visible_text else (),
                                parsed_tool_calls=tuple(
                                    {"call_id": c.call_id, "name": c.name, "arguments": dict(c.arguments)}
                                    for c in calls
                                ),
                                tool_results_meta=tuple(
                                    {"name": c.name, "ok": bool(call_cache[c.call_id][1].ok), "code": str(call_cache[c.call_id][1].code)}
                                    for c in calls if c.call_id in call_cache
                                ),
                                hook_decisions=("tool_batch:committed",),
                                finish_reason=finish_reason,
                            )
                        )
                    except Exception:
                        pass

                active_tool_calls = None
                paired_tool_call_indexes = set()

            # ``range`` is bounded by the immutable limit.  Normally this is
            # reached through the next iteration's budget check, but keeping a
            # terminal branch here makes a zero-message fake deterministic.
            return budget_result("model_turns")
        except BudgetExceeded as exhausted:
            return budget_result(exhausted.reason)
        except Exception as error:
            if token.is_cancelled():
                return cancellation_result()
            log_failure(logger, 'RUN_FAILED', error)
            return finish(
                AgentStatus.FAILED,
                text="".join(all_displayed_text),
                error=_safe_error("RUN_FAILED", error),
                event_type=AgentEventType.FAILED,
            )
        finally:
            token.close()


def run_agent(
    context: RunContext,
    user_message: str,
    model_adapter: ModelAdapter,
    tool_registry: ToolRegistry,
    **kwargs: Any,
) -> AgentRunResult:
    """Functional convenience wrapper around :class:`AgentRunner`."""

    return AgentRunner(model_adapter, tool_registry, **kwargs).run(context, user_message)


# Names used by early host prototypes; they remain aliases, not separate
# implementations, so there is still one audited runner.
DataCenterAgent = AgentRunner
Agent = AgentRunner


__all__ = ["Agent", "AgentRunner", "DataCenterAgent", "run_agent", "unfinished_work_announcement"]
