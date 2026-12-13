"""Domain-neutral lifecycle hook protocol for :class:`AgentRunner`.

Hosts inject domain-specific behavior (clarification gating, plan mode,
query-owner deferral, HTML delivery verification, answer completeness checks,
and tool-format hints) through :class:`HarnessHooks` instead of embedding
domain branches or tool-name literals inside ``runner.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import re
import unicodedata
from typing import Any, Literal, Protocol

from tools.llm_transport import strip_think_blocks
from .contracts import AgentTurn, RunContext, ToolCall, ToolResult
from .model_adapter import MalformedToolCallError


_CONTINUE_ANNOUNCEMENT = "请直接调用工具继续执行，不要只描述计划。"
_CONTINUE_EMPTY = (
    "上一条没有可见回答，也没有成功的查询结果。"
    "请调用工具查出数据后再用简短中文回答，不要空回复。"
)
_CONTINUE_INCOMPLETE_PREFIX = "上一条回答不完整："
_CONTINUE_INCOMPLETE = (
    _CONTINUE_INCOMPLETE_PREFIX
    + "{reason}。请重新给出完整回答，包含已确认现象、可能原因、缺失证据和下一步检查；"
    "不要只补一句结论，没有把握的部分明确标注为推断。"
)
_COLON_MARKERS = (
    "让我", "我来", "我再", "接下来", "继续读", "继续看", "继续查",
    "继续分析", "先读", "先看", "我先", "现在我将", "下面我", "我需要",
)
_LOOSE_PREFIXES = (
    "让我", "我来", "我先", "我再", "我需要", "现在我将", "现在我来", "现在我",
    "接下来我", "接下来让", "接下来", "下面我", "下面让", "好的，我", "好的，让",
    "明白，我", "明白了，我", "需要继续",
)
_DIRECT_ACTION_PREFIXES = (
    "先看", "先读", "先查", "先检查", "先查看", "先了解",
    "继续看", "继续读", "继续查", "继续查看", "继续读取", "继续分析", "继续检查",
    "接下来看", "接下来读", "接下来查", "接下来查看", "接下来读取", "接下来分析",
)
_ACTION_STARTS = (
    "查", "搜", "看", "读", "检查", "分析", "核对", "验证",
    "执行", "调用", "确认", "定位", "打开", "获取", "尝试", "了解", "浏览",
)
_COLON_ONLY_PREFIXES = ("下面", "接下来")
_MAX_ANNOUNCEMENT_CONTINUATIONS = 2
_MAX_UNFINISHED_CONTINUATIONS = 3
_MAX_TOTAL_ANNOUNCEMENT_CONTINUATIONS = 16
_USER_DECLINED_CODES = frozenset({
    "USER_DECLINED_FILE_CHANGE",
    "USER_DECLINED_ACTION",
    "USER_CANCELLED_PLAN",
})


def unfinished_work_announcement(text: str) -> bool:
    """Return True when visible text only announces a next step without calling a tool."""
    visible, _reasoning, _unclosed = strip_think_blocks(str(text or ""))
    body = visible.strip()
    if not body or len(body) > 240 or body.count("\n") > 2:
        return False
    if body[-1] in ":：" and (
        any(marker in body for marker in _COLON_MARKERS)
        or body.startswith(_COLON_ONLY_PREFIXES)
    ):
        return True
    core = body.rstrip("。 ")
    if not core or body.endswith(("！", "!", "？", "?")):
        return False
    clauses = [body]
    parts = [p.strip() for p in re.split(r"[。；;，,\n]+", core) if p.strip()]
    if parts:
        last_part = parts[-1]
        tail_punct = "。" if body.endswith("。") else ""
        candidate = last_part + tail_punct
        if candidate not in clauses:
            clauses.append(candidate)
    for idx, clause in enumerate(clauses):
        clean_clause = clause.strip()
        if not clean_clause:
            continue
        if clean_clause.startswith(_DIRECT_ACTION_PREFIXES):
            if clean_clause[-1] == "。" or not unicodedata.category(clean_clause[-1]).startswith("P"):
                return True
        action = next(
            (clean_clause[len(prefix):].lstrip() for prefix in _LOOSE_PREFIXES if clean_clause.startswith(prefix)),
            "",
        )
        if not action:
            continue
        if idx == 0 and any(mark in action.rstrip("。") for mark in "。，,；;\n"):
            continue
        if action.startswith(_ACTION_STARTS) or action.startswith(("重新", "继续", "先", "进一步", "深入", "全面")):
            if clean_clause[-1] == "。" or not unicodedata.category(clean_clause[-1]).startswith("P"):
                return True
    return False


def _intranet_soft_mode() -> bool:
    try:
        from tools.intranet_mode import is_intranet_open
        return bool(is_intranet_open())
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class BeforeTurnOutcome:
    """Optional deferral or host-generated, budgeted prompt suffix returned by ``before_turn``."""

    defer_reason: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    prompt_suffix: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", dict(self.payload or {}))


@dataclass(frozen=True, slots=True)
class HookDecision:
    """Decision returned by ``pre_tool_use`` before dispatching one tool call."""

    action: Literal[
        "allow",
        "deny_with_result",
        "halt_clarify",
        "halt_plan",
        "halt_cancelled",
        "halt_policy_blocked",
    ] = "allow"
    result: ToolResult | None = None
    question: str = ""
    candidate_ids: tuple[str, ...] = ()
    plan_summary: str = ""
    plan_steps: tuple[str, ...] = ()
    error_code: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidate_ids", tuple(self.candidate_ids or ()))
        object.__setattr__(self, "plan_steps", tuple(self.plan_steps or ()))
        object.__setattr__(self, "payload", dict(self.payload or {}))

    @classmethod
    def allow(cls) -> "HookDecision":
        return cls(action="allow")

    @classmethod
    def deny_with_result(
        cls,
        result: ToolResult,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> "HookDecision":
        return cls(action="deny_with_result", result=result, payload=payload or {})

    @classmethod
    def halt_clarify(
        cls,
        question: str,
        *,
        candidate_ids: Sequence[str] = (),
        payload: Mapping[str, Any] | None = None,
    ) -> "HookDecision":
        return cls(
            action="halt_clarify",
            question=str(question or ""),
            candidate_ids=tuple(str(item) for item in candidate_ids),
            payload=payload or {},
        )

    @classmethod
    def halt_plan(
        cls,
        summary: str,
        *,
        steps: Sequence[str] = (),
        payload: Mapping[str, Any] | None = None,
    ) -> "HookDecision":
        return cls(
            action="halt_plan",
            plan_summary=str(summary or ""),
            plan_steps=tuple(str(item) for item in steps),
            payload=payload or {},
        )

    @classmethod
    def halt_cancelled(
        cls,
        error_code: str,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> "HookDecision":
        return cls(action="halt_cancelled", error_code=str(error_code or "CANCELLED"), payload=payload or {})

    @classmethod
    def halt_policy_blocked(
        cls,
        error_code: str,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> "HookDecision":
        return cls(action="halt_policy_blocked", error_code=str(error_code or "POLICY_DENIED"), payload=payload or {})


@dataclass(frozen=True, slots=True)
class PostToolAction:
    """Action returned by ``post_tool_use`` after a tool finishes executing."""

    action: Literal["continue", "halt_cancelled", "halt_failed", "emit_plan"] = "continue"
    error_code: str = ""
    text: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", dict(self.payload or {}))

    @classmethod
    def keep(cls) -> "PostToolAction":
        return cls(action="continue")

    @classmethod
    def halt_cancelled(
        cls,
        error_code: str,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> "PostToolAction":
        return cls(action="halt_cancelled", error_code=str(error_code or "CANCELLED"), payload=payload or {})

    @classmethod
    def halt_failed(
        cls,
        error_code: str,
        *,
        text: str = "",
        payload: Mapping[str, Any] | None = None,
    ) -> "PostToolAction":
        return cls(action="halt_failed", error_code=str(error_code or "TOOL_FAILED"), text=text, payload=payload or {})

    @classmethod
    def emit_plan(cls, payload: Mapping[str, Any]) -> "PostToolAction":
        return cls(action="emit_plan", payload=payload)


@dataclass(frozen=True, slots=True)
class TurnLoopSnapshot:
    """Read-only view of loop counters exposed to ``on_no_tool_turn``."""

    turn_index: int
    question: str
    visible_text: str
    complete_text: str
    tools_executed_in_run: int
    announcement_continuations: int
    total_announcement_continuations: int
    unfinished_continuations: int
    tool_results: tuple[ToolResult, ...]
    context: RunContext


@dataclass(frozen=True, slots=True)
class NoToolDecision:
    """Decision for a model turn that produced no tool calls."""

    action: Literal["accept", "continue_transient", "fail"] = "accept"
    feedback_prompt: str = ""
    annotated_text: str | None = None
    error_code: str = ""
    failure_reason: str | None = None
    record_assistant_draft: bool = True
    counter_kind: Literal["", "announcement", "unfinished"] = ""
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", dict(self.payload or {}))


@dataclass(frozen=True, slots=True)
class VerifyOutcome:
    """Final-answer verification result (at most one retry permitted)."""

    accepted: bool = True
    final_text: str | None = None
    retry_feedback: str = ""
    error_code: str = ""
    verification_updates: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "verification_updates", dict(self.verification_updates or {}))


class HarnessHooks(Protocol):
    """Host-supplied lifecycle hooks for :class:`AgentRunner`."""

    def before_turn(self, turn_index: int, ctx: RunContext) -> str | BeforeTurnOutcome | None:
        ...

    def format_repair_hint(self, error: MalformedToolCallError, allowed_tools: frozenset[str]) -> str:
        ...

    def pre_tool_use(self, call: ToolCall, ctx: RunContext) -> HookDecision:
        ...

    def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext) -> PostToolAction:
        ...

    def should_preserve_committed_result(self, call: ToolCall, result: ToolResult, ctx: RunContext) -> bool:
        ...

    def on_no_tool_turn(self, turn: AgentTurn, state: TurnLoopSnapshot) -> NoToolDecision:
        ...

    def verify_completion(
        self,
        final_text: str,
        results: Sequence[ToolResult],
        ctx: RunContext,
        *,
        question: str = "",
        verification: Mapping[str, Any] | None = None,
    ) -> VerifyOutcome:
        ...


class DefaultHarnessHooks:
    """Domain-neutral default hook implementation."""

    def before_turn(self, turn_index: int, ctx: RunContext) -> str | BeforeTurnOutcome | None:
        return None

    def format_repair_hint(self, error: MalformedToolCallError, allowed_tools: frozenset[str]) -> str:
        return ""

    def pre_tool_use(self, call: ToolCall, ctx: RunContext) -> HookDecision:
        return HookDecision.allow()

    def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext) -> PostToolAction:
        if not result.ok and result.code in _USER_DECLINED_CODES:
            return PostToolAction.halt_cancelled(result.code)
        return PostToolAction.keep()

    def should_preserve_committed_result(self, call: ToolCall, result: ToolResult, ctx: RunContext) -> bool:
        if not result.ok:
            return False
        limits = result.limits if isinstance(result.limits, Mapping) else {}
        return bool(
            limits.get("mutation_committed") is True
            or limits.get("file_change_committed") is True
        )

    def on_no_tool_turn(self, turn: AgentTurn, state: TurnLoopSnapshot) -> NoToolDecision:
        visible_clean, _, _ = strip_think_blocks(state.visible_text)
        complete_clean, _, _ = strip_think_blocks(state.complete_text)
        announced = (
            unfinished_work_announcement(visible_clean)
            or unfinished_work_announcement(complete_clean)
        )
        stripped_visible = visible_clean.strip()
        if (
            announced
            and state.announcement_continuations < _MAX_ANNOUNCEMENT_CONTINUATIONS
            and state.total_announcement_continuations < _MAX_TOTAL_ANNOUNCEMENT_CONTINUATIONS
        ):
            spoken = visible_clean if stripped_visible else complete_clean
            return NoToolDecision(
                action="continue_transient",
                feedback_prompt=_CONTINUE_ANNOUNCEMENT,
                annotated_text=spoken,
                record_assistant_draft=True,
                counter_kind="announcement",
                payload={"announced": True},
            )
        if not stripped_visible and state.unfinished_continuations < _MAX_UNFINISHED_CONTINUATIONS:
            return NoToolDecision(
                action="continue_transient",
                feedback_prompt=_CONTINUE_EMPTY,
                record_assistant_draft=False,
                counter_kind="unfinished",
                payload={"announced": bool(announced)},
            )
        if not stripped_visible:
            return NoToolDecision(
                action="accept",
                annotated_text="模型没有输出内容",
                failure_reason="empty_output",
                payload={"announced": bool(announced)},
            )
        return NoToolDecision(
            action="accept",
            annotated_text=visible_clean,
            payload={"announced": bool(announced)},
        )

    def verify_completion(
        self,
        final_text: str,
        results: Sequence[ToolResult],
        ctx: RunContext,
        *,
        question: str = "",
        verification: Mapping[str, Any] | None = None,
    ) -> VerifyOutcome:
        return VerifyOutcome(accepted=True, final_text=final_text)


class LegacyCallbackHookAdapter(DefaultHarnessHooks):
    """Bridge legacy runner callbacks (``answer_validator``, ``delivery_check``, etc.) onto ``HarnessHooks``."""

    def __init__(
        self,
        *,
        delegate: HarnessHooks | None = None,
        answer_validator: Callable[[str], str | None] | None = None,
        delivery_check: Callable[[Sequence[ToolResult]], tuple[bool, str]] | None = None,
        final_query_answer: Callable[[str, str, Sequence[ToolResult], dict[str, Any]], str] | None = None,
    ) -> None:
        self._delegate = delegate or DefaultHarnessHooks()
        self._answer_validator = answer_validator
        self._delivery_check = delivery_check
        self._final_query_answer = final_query_answer

    def before_turn(self, turn_index: int, ctx: RunContext) -> str | BeforeTurnOutcome | None:
        return self._delegate.before_turn(turn_index, ctx)

    def format_repair_hint(self, error: MalformedToolCallError, allowed_tools: frozenset[str]) -> str:
        return self._delegate.format_repair_hint(error, allowed_tools)

    def pre_tool_use(self, call: ToolCall, ctx: RunContext) -> HookDecision:
        return self._delegate.pre_tool_use(call, ctx)

    def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext) -> PostToolAction:
        action = self._delegate.post_tool_use(call, result, ctx)
        if action.action != "continue":
            return action
        return super().post_tool_use(call, result, ctx)

    def should_preserve_committed_result(self, call: ToolCall, result: ToolResult, ctx: RunContext) -> bool:
        return bool(self._delegate.should_preserve_committed_result(call, result, ctx))

    def on_no_tool_turn(self, turn: AgentTurn, state: TurnLoopSnapshot) -> NoToolDecision:
        decision = self._delegate.on_no_tool_turn(turn, state)
        if decision.action != "accept":
            return decision
        text = state.visible_text if decision.annotated_text is None else decision.annotated_text
        if self._answer_validator is None:
            return decision
        try:
            answer_gap = str(self._answer_validator(text) or "")
        except Exception:
            answer_gap = ""
        if not answer_gap:
            return decision
        if _intranet_soft_mode():
            annotated = (
                text + "\n\n> 分析可能不完整：" + answer_gap + "（内网模式：未强制重写）"
            )
            return NoToolDecision(
                action="accept",
                annotated_text=annotated,
                failure_reason=decision.failure_reason,
                payload=decision.payload,
            )
        if state.unfinished_continuations < _MAX_UNFINISHED_CONTINUATIONS:
            return NoToolDecision(
                action="continue_transient",
                feedback_prompt=_CONTINUE_INCOMPLETE.format(reason=answer_gap),
                annotated_text=text,
                record_assistant_draft=bool(text),
                counter_kind="unfinished",
                payload={"incomplete": True, "reason": answer_gap},
            )
        return NoToolDecision(
            action="fail",
            annotated_text=text,
            error_code="INCOMPLETE_ANSWER:" + answer_gap,
            payload={"incomplete": True, "reason": answer_gap},
        )

    def verify_completion(
        self,
        final_text: str,
        results: Sequence[ToolResult],
        ctx: RunContext,
        *,
        question: str = "",
        verification: Mapping[str, Any] | None = None,
    ) -> VerifyOutcome:
        text = final_text
        updates: dict[str, Any] = {}
        if self._final_query_answer is not None and verification is not None:
            mutable = dict(verification)
            text = self._final_query_answer(question, text, results, mutable)
            for key, value in mutable.items():
                if verification.get(key) != value:
                    updates[key] = value
        outcome = self._delegate.verify_completion(
            text, results, ctx, question=question, verification=verification,
        )
        if not outcome.accepted:
            return outcome
        if outcome.final_text is not None:
            text = outcome.final_text
        if outcome.verification_updates:
            updates.update(dict(outcome.verification_updates))
        if self._delivery_check is not None:
            delivered, detail = self._delivery_check(results)
            if not delivered:
                return VerifyOutcome(
                    accepted=False,
                    final_text=detail,
                    retry_feedback=detail + " 请核对磁盘进度后完成交付，保留已经写入的内容。",
                    error_code="ARTIFACT_INCOMPLETE",
                    verification_updates=updates,
                )
            text = (text + "\n\n" + detail).strip()
        return VerifyOutcome(accepted=True, final_text=text, verification_updates=updates)


__all__ = [
    "BeforeTurnOutcome",
    "DefaultHarnessHooks",
    "HarnessHooks",
    "HookDecision",
    "LegacyCallbackHookAdapter",
    "NoToolDecision",
    "PostToolAction",
    "TurnLoopSnapshot",
    "VerifyOutcome",
    "unfinished_work_announcement",
]
