# -*- coding: utf-8 -*-
"""Per-workspace mutex gate and bounded lossless event queue for desktop Agent hosts.

Strictly lives under ``ui/agent_host/`` and must never import ``panels/``.
"""

from __future__ import annotations

from collections import deque
import os
import threading


_COALESCIBLE_DELTA_KINDS = frozenset({
    'assistant_delta',
    'reasoning_delta',
    'text_delta',
    'model_text_delta',
    'model_reasoning_delta',
})


from tools.workbench.sandbox import (
    GLOBAL_WORKSPACE_GATE,
    WorkspaceExecutionGate,
    _canonical_workspace_key,
    _workspace_paths_overlap,
)


class LosslessEventQueue:
    """Thread-safe event queue that coalesces consecutive streaming deltas and tracks watermarks.

    Structural events (``step``, ``tool``, ``approval``, ``context_budget``,
    ``status``, ``final``, ``error``, ``tool_format_repair``, etc.) are preserved
    in arrival order up to ``max_structural_items`` with explicit drop counters.
    """

    def __init__(
        self,
        *,
        max_delta_chars: int = 512 * 1024,
        max_structural_items: int = 2048,
    ) -> None:
        self._lock = threading.Lock()
        self._items: deque[list[str]] = deque()  # [task_id, kind, content]
        self._max_delta_chars = max(4096, int(max_delta_chars))
        self._max_structural_items = max(64, int(max_structural_items))
        self._delta_chars = 0
        self._structural_count = 0
        self.dropped_delta_chars = 0
        self.dropped_structural_count = 0

    def push(self, task_id: str, kind: str, content: str) -> None:
        tid = str(task_id or '')
        ev_kind = str(kind or '')
        text = str(content or '')
        with self._lock:
            if ev_kind in _COALESCIBLE_DELTA_KINDS:
                if not text:
                    return
                avail = max(0, self._max_delta_chars - self._delta_chars)
                if avail <= 0:
                    self.dropped_delta_chars += len(text)
                    return
                chunk = text[:avail]
                if len(chunk) < len(text):
                    self.dropped_delta_chars += len(text) - len(chunk)
                if self._items and self._items[-1][0] == tid and self._items[-1][1] == ev_kind:
                    self._items[-1][2] += chunk
                else:
                    self._items.append([tid, ev_kind, chunk])
                self._delta_chars += len(chunk)
                return

            if self._structural_count >= self._max_structural_items:
                # Evict oldest non-terminal progress noise ('tool'/'status') before dropping new structural event
                evicted = False
                for idx, old in enumerate(self._items):
                    if old[1] not in _COALESCIBLE_DELTA_KINDS and old[1] in {'tool', 'status'}:
                        del self._items[idx]
                        self._structural_count -= 1
                        self.dropped_structural_count += 1
                        evicted = True
                        break
                if not evicted:
                    self.dropped_structural_count += 1
                    return
            self._items.append([tid, ev_kind, text])
            self._structural_count += 1

    def drain(self) -> list[tuple[str, str, str]]:
        with self._lock:
            out = [(item[0], item[1], item[2]) for item in self._items]
            self._items.clear()
            self._delta_chars = 0
            self._structural_count = 0
            return out

    def clear(self, task_id: str | None = None) -> None:
        with self._lock:
            if task_id is None:
                self._items.clear()
                self._delta_chars = 0
                self._structural_count = 0
                return
            tid = str(task_id or '')
            kept: deque[list[str]] = deque()
            delta_chars = 0
            structural_count = 0
            for item in self._items:
                if item[0] == tid:
                    continue
                kept.append(item)
                if item[1] in _COALESCIBLE_DELTA_KINDS:
                    delta_chars += len(item[2])
                else:
                    structural_count += 1
            self._items = kept
            self._delta_chars = delta_chars
            self._structural_count = structural_count

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


__all__ = [
    'GLOBAL_WORKSPACE_GATE',
    'LosslessEventQueue',
    'WorkspaceExecutionGate',
]
