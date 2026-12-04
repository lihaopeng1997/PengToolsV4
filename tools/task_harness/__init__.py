# -*- coding: utf-8 -*-
"""Domain-routed quick-task harness runner and safety guards."""

from __future__ import annotations

from .runner import (
    TaskGuardError,
    guard_sql_output,
    inspect_linux_query,
    inspect_mongo_query,
    inspect_redis_query,
    inspect_sql_draft,
    inspect_task_output,
    run_quick_task,
    strip_markdown_fence,
)

__all__ = [
    'TaskGuardError',
    'guard_sql_output',
    'inspect_linux_query',
    'inspect_mongo_query',
    'inspect_redis_query',
    'inspect_sql_draft',
    'inspect_task_output',
    'run_quick_task',
    'strip_markdown_fence',
]
