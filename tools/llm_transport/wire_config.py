# -*- coding: utf-8 -*-
"""Shared wire configuration limits for intranet chat and Agent requests."""
from __future__ import annotations

from typing import Any

CHAT_DEFAULT_MAX_TOKENS = 8192
CHAT_MAX_TOKENS_CEILING = 32768
AGENT_DEFAULT_MAX_TOKENS = 16384
AGENT_MAX_TOKENS_CEILING = 32768
MIN_MAX_TOKENS = 16


def normalize_max_tokens(
    raw_value: Any,
    *,
    default: int = CHAT_DEFAULT_MAX_TOKENS,
    ceiling: int = AGENT_MAX_TOKENS_CEILING,
) -> int:
    """Clamp configured ``max_tokens`` into ``[16, ceiling]`` without crushing Agent 16K/32K."""
    if raw_value in (None, ""):
        return max(MIN_MAX_TOKENS, min(ceiling, int(default)))
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError, OverflowError):
        parsed = int(default)
    if parsed <= 0:
        parsed = int(default)
    return max(MIN_MAX_TOKENS, min(ceiling, parsed))
