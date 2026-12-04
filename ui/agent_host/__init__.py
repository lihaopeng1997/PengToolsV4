# -*- coding: utf-8 -*-
"""Shared PyQt6 Agent host infrastructure (workspace gate + lossless event queue)."""

from .session_controller import (
    GLOBAL_WORKSPACE_GATE,
    LosslessEventQueue,
    WorkspaceExecutionGate,
)

__all__ = [
    'GLOBAL_WORKSPACE_GATE',
    'LosslessEventQueue',
    'WorkspaceExecutionGate',
]
