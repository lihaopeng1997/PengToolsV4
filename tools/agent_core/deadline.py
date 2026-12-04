"""Run-scoped wall-clock deadline token layered over :class:`CancellationToken`.

Combining user cancellation and ``BudgetLimits.max_duration_s`` into one
``CancellationToken`` subclass lets HTTP streams, subprocesses, and database
queries abort immediately when the run's wall-clock budget expires, rather than
waiting until the next turn boundary.
"""

from __future__ import annotations

import threading
import time

from .contracts import CancellationToken


class RunDeadlineToken(CancellationToken):
    """One-way cancellation token triggered by parent cancel OR wall-clock timeout."""

    __slots__ = ("_parent", "_deadline", "_timer", "_parent_cb", "_closed")

    def __init__(
        self,
        parent: CancellationToken | None = None,
        *,
        max_duration_s: float | None = None,
        deadline: float | None = None,
    ) -> None:
        super().__init__()
        self._parent = parent
        self._closed = False
        self._timer: threading.Timer | None = None
        self._parent_cb = None

        computed_deadline: float | None = None
        if deadline is not None:
            computed_deadline = float(deadline)
        if max_duration_s is not None and float(max_duration_s) > 0:
            duration_deadline = time.monotonic() + float(max_duration_s)
            computed_deadline = (
                min(computed_deadline, duration_deadline)
                if computed_deadline is not None
                else duration_deadline
            )
        self._deadline = computed_deadline

        if parent is not None:
            if parent.is_cancelled():
                super().cancel(parent.reason)
            else:
                add_listener = getattr(parent, "add_listener", None)
                if callable(add_listener):
                    def _propagate(reason: str) -> None:
                        super(RunDeadlineToken, self).cancel(reason or "cancelled")
                    self._parent_cb = _propagate
                    add_listener(_propagate)

        if self._deadline is not None and not self.is_cancelled():
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                super().cancel("timeout")
            else:
                timer = threading.Timer(remaining, self._on_timeout)
                timer.daemon = True
                timer.name = "agent-run-deadline"
                self._timer = timer
                timer.start()

    def _on_timeout(self) -> None:
        if not self._closed:
            super().cancel("timeout")

    @property
    def deadline(self) -> float | None:
        return self._deadline

    def remaining_seconds(self) -> float | None:
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - time.monotonic())

    def is_cancelled(self) -> bool:
        if super().is_cancelled():
            return True
        if self._parent is not None and self._parent.is_cancelled():
            super().cancel(self._parent.reason)
            return True
        if self._deadline is not None and time.monotonic() >= self._deadline:
            super().cancel("timeout")
            return True
        return False

    @property
    def reason(self) -> str:
        if self._parent is not None and self._parent.is_cancelled():
            return self._parent.reason
        if self._deadline is not None and not super().is_cancelled() and time.monotonic() >= self._deadline:
            super().cancel("timeout")
        return super().reason

    def cancel(self, reason: str = "cancelled") -> None:
        super().cancel(reason)
        if self._timer is not None:
            try:
                self._timer.cancel()
            except Exception:
                pass

    def close(self) -> None:
        """Stop the background deadline timer and detach from the parent token."""
        self._closed = True
        if self._timer is not None:
            try:
                self._timer.cancel()
            except Exception:
                pass
            self._timer = None
        if self._parent is not None and self._parent_cb is not None:
            remove_listener = getattr(self._parent, "remove_listener", None)
            if callable(remove_listener):
                try:
                    remove_listener(self._parent_cb)
                except Exception:
                    pass
            self._parent_cb = None

    def __enter__(self) -> "RunDeadlineToken":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()


__all__ = ["RunDeadlineToken"]
