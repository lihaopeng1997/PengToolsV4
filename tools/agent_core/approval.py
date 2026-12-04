"""Pure-Python approval policy contracts decoupled from Qt dialogs.

Worker threads construct :class:`ApprovalRequest` payloads and block on an
:class:`ApprovalFuture` (or delegate to a host :class:`ApprovalPolicy`) while
observing :class:`CancellationToken`. UI layers resolve futures asynchronously
without entering nested modal event loops.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import threading
import time
from typing import Any, Protocol
import uuid

from .contracts import CancellationToken
from .tool_spec import RiskLevel


class ApprovalDecisionKind(str, Enum):
    """Explicit outcome of one human approval step."""

    APPROVE_ONCE = "approve_once"
    APPROVE_FOR_RUN_TARGET = "approve_for_run_target"
    DENY = "deny"
    CANCEL_RUN = "cancel_run"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """Host-owned, serializable approval prompt emitted by a tool or hook."""

    request_id: str
    run_id: str
    kind: str
    title: str
    summary: str
    tool_name: str = ""
    target: str = ""
    risk_level: RiskLevel = RiskLevel.WRITE
    allow_grant_target: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "request_id", str(self.request_id or uuid.uuid4().hex))
        object.__setattr__(self, "run_id", str(self.run_id or ""))
        object.__setattr__(self, "kind", str(self.kind or "action"))
        object.__setattr__(self, "title", str(self.title or ""))
        object.__setattr__(self, "summary", str(self.summary or ""))
        object.__setattr__(self, "tool_name", str(self.tool_name or ""))
        object.__setattr__(self, "target", str(self.target or ""))
        object.__setattr__(self, "risk_level", RiskLevel(self.risk_level))
        object.__setattr__(self, "details", dict(self.details or {}))

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "run_id": self.run_id,
            "kind": self.kind,
            "title": self.title,
            "summary": self.summary,
            "tool_name": self.tool_name,
            "target": self.target,
            "risk_level": self.risk_level.value,
            "allow_grant_target": self.allow_grant_target,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """Immutable decision resolved by a human or host policy."""

    kind: ApprovalDecisionKind
    note: str = ""

    @property
    def approved(self) -> bool:
        return self.kind in {
            ApprovalDecisionKind.APPROVE_ONCE,
            ApprovalDecisionKind.APPROVE_FOR_RUN_TARGET,
        }

    @property
    def grant_target(self) -> bool:
        return self.kind is ApprovalDecisionKind.APPROVE_FOR_RUN_TARGET

    @property
    def cancelled(self) -> bool:
        return self.kind is ApprovalDecisionKind.CANCEL_RUN

    @classmethod
    def approve_once(cls, note: str = "") -> "ApprovalDecision":
        return cls(ApprovalDecisionKind.APPROVE_ONCE, note=note)

    @classmethod
    def approve_for_target(cls, note: str = "") -> "ApprovalDecision":
        return cls(ApprovalDecisionKind.APPROVE_FOR_RUN_TARGET, note=note)

    @classmethod
    def deny(cls, note: str = "") -> "ApprovalDecision":
        return cls(ApprovalDecisionKind.DENY, note=note)

    @classmethod
    def cancel(cls, note: str = "") -> "ApprovalDecision":
        return cls(ApprovalDecisionKind.CANCEL_RUN, note=note)


class ApprovalFuture:
    """One-shot thread-safe synchronization handle for asynchronous approvals."""

    __slots__ = ("request", "_event", "_lock", "_decision")

    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._decision: ApprovalDecision | None = None

    @property
    def done(self) -> bool:
        return self._event.is_set()

    def resolve(self, decision: ApprovalDecision) -> bool:
        if not isinstance(decision, ApprovalDecision):
            raise TypeError("decision must be an ApprovalDecision")
        with self._lock:
            if self._event.is_set():
                return False
            self._decision = decision
            self._event.set()
            return True

    def cancel(self, note: str = "cancelled") -> bool:
        return self.resolve(ApprovalDecision.cancel(note=note))

    def wait(
        self,
        *,
        cancellation: CancellationToken | None = None,
        timeout: float | None = None,
        poll_interval: float = 0.05,
    ) -> ApprovalDecision:
        """Block until resolved, cancelled, or timed out (never deadlocks)."""
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        token_deadline = getattr(cancellation, "deadline", None) if cancellation is not None else None
        if isinstance(token_deadline, (int, float)):
            deadline = min(deadline, float(token_deadline)) if deadline is not None else float(token_deadline)
        unsub = None
        if cancellation is not None:
            add_listener = getattr(cancellation, "add_listener", None)
            remove_listener = getattr(cancellation, "remove_listener", None)
            if callable(add_listener):
                def _on_cancel(reason: str) -> None:
                    self.cancel(reason or cancellation.reason or "cancelled")
                add_listener(_on_cancel)
                if callable(remove_listener):
                    unsub = lambda: remove_listener(_on_cancel)
        try:
            while True:
                if self._event.is_set():
                    with self._lock:
                        return self._decision or ApprovalDecision.cancel("cancelled")
                if cancellation is not None and cancellation.is_cancelled():
                    self.cancel(cancellation.reason or "cancelled")
                    with self._lock:
                        return self._decision or ApprovalDecision.cancel(cancellation.reason or "cancelled")
                wait_s = max(0.01, float(poll_interval))
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.cancel("timeout")
                        with self._lock:
                            return self._decision or ApprovalDecision.cancel("timeout")
                    wait_s = min(wait_s, remaining)
                self._event.wait(wait_s)
        finally:
            if unsub is not None:
                try:
                    unsub()
                except Exception:
                    pass


class ApprovalPolicy(Protocol):
    """Host-owned policy invoked when an action requires human approval."""

    def request_approval(
        self,
        request: ApprovalRequest,
        *,
        cancellation: CancellationToken,
    ) -> ApprovalDecision:
        ...


class CallbackApprovalPolicy:
    """Adapter bridging legacy ``confirm_cb`` / ``confirm_file_cb`` callbacks."""

    def __init__(
        self,
        *,
        confirm_cb: Callable[[str, str], bool] | None = None,
        confirm_file_cb: Callable[[str, str], tuple[bool, bool]] | None = None,
    ) -> None:
        self._confirm_cb = confirm_cb
        self._confirm_file_cb = confirm_file_cb

    def request_approval(
        self,
        request: ApprovalRequest,
        *,
        cancellation: CancellationToken,
    ) -> ApprovalDecision:
        if cancellation.is_cancelled():
            return ApprovalDecision.cancel(cancellation.reason)
        if request.allow_grant_target and callable(self._confirm_file_cb):
            accepted, allow_continued = self._confirm_file_cb(request.title, request.summary)
            if cancellation.is_cancelled():
                return ApprovalDecision.cancel(cancellation.reason)
            if accepted:
                return (
                    ApprovalDecision.approve_for_target()
                    if allow_continued
                    else ApprovalDecision.approve_once()
                )
            return ApprovalDecision.deny()
        if callable(self._confirm_cb):
            accepted = bool(self._confirm_cb(request.title, request.summary))
            if cancellation.is_cancelled():
                return ApprovalDecision.cancel(cancellation.reason)
            return ApprovalDecision.approve_once() if accepted else ApprovalDecision.deny()
        return ApprovalDecision.deny("no_approval_handler")


__all__ = [
    "ApprovalDecision",
    "ApprovalDecisionKind",
    "ApprovalFuture",
    "ApprovalPolicy",
    "ApprovalRequest",
    "CallbackApprovalPolicy",
]
