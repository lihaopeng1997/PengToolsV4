# -*- coding: utf-8 -*-
"""Unified intranet LLM transport primitives shared across chat and Agent hosts."""
from __future__ import annotations

from .http_stream import (
    compute_retry_backoff_seconds,
    extract_response_socket,
    force_close_http_response,
    sleep_cancelable,
)
from .protocol_strategy import (
    DUMMY_TOOL_CALL_IDS,
    ProtocolMode,
    classify_tools_rejection,
    coerce_value_with_schema,
    is_dummy_tool_call_id,
    normalize_tool_call_id,
)
from .think_filter import ThinkTagStreamFilter, strip_think_blocks
from .wire_config import (
    AGENT_DEFAULT_MAX_TOKENS,
    AGENT_MAX_TOKENS_CEILING,
    CHAT_DEFAULT_MAX_TOKENS,
    CHAT_MAX_TOKENS_CEILING,
    normalize_max_tokens,
)

__all__ = [
    "AGENT_DEFAULT_MAX_TOKENS",
    "AGENT_MAX_TOKENS_CEILING",
    "CHAT_DEFAULT_MAX_TOKENS",
    "CHAT_MAX_TOKENS_CEILING",
    "DUMMY_TOOL_CALL_IDS",
    "ProtocolMode",
    "ThinkTagStreamFilter",
    "classify_tools_rejection",
    "coerce_value_with_schema",
    "compute_retry_backoff_seconds",
    "extract_response_socket",
    "force_close_http_response",
    "is_dummy_tool_call_id",
    "normalize_max_tokens",
    "normalize_tool_call_id",
    "sleep_cancelable",
    "strip_think_blocks",
]
