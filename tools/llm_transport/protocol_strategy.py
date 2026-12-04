# -*- coding: utf-8 -*-
"""Mutually exclusive tool protocol strategy and uniform call normalization."""
from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
import json
from typing import Any


class ProtocolMode(str, Enum):
    NATIVE_TOOLS = "native_tools"
    STRICT_JSON = "strict_json"
    XML_TEXT_TOOLS = "xml_text_tools"
    TEXT_ONLY = "text_only"


# Common dummy IDs emitted by vLLM / OneAPI / Qwen gateways on every turn.
# Re-scoping them per turn prevents Turn 2 `call_0` from colliding with Turn 1
# `call_0` in AgentRunner's cross-turn call_cache (`TOOL_CALL_CONFLICT`).
DUMMY_TOOL_CALL_IDS = frozenset(
    {
        "0",
        "1",
        "call_0",
        "call_1",
        "tool_0",
        "tool_1",
        "fc_0",
        "function_0",
        "id_0",
        "null",
        "none",
    }
)


def is_dummy_tool_call_id(call_id: str | None) -> bool:
    cleaned = str(call_id or "").strip().lower()
    return (not cleaned) or (cleaned in DUMMY_TOOL_CALL_IDS)


def normalize_tool_call_id(
    raw_id: str | None,
    *,
    turn_prefix: str,
    order: int,
) -> tuple[str, bool]:
    """Return ``(effective_id, synthesized)`` with turn-scoped safety for dummy/missing IDs."""
    cleaned = str(raw_id or "").strip()
    if is_dummy_tool_call_id(cleaned):
        return f"{turn_prefix}{order + 1}", True
    return cleaned, False


def classify_tools_rejection(
    status_code: int | None,
    message: str,
    hint: str = "",
) -> str:
    """Classify a gateway/SSE error into ``'capability_rejected'``, ``'bad_request'``, or ``'unknown'``.

    Shared by both HTTP 400/422 and SSE error paths so tool-argument validation
    errors or context-length overflows never poison native tool capability.
    """
    if status_code is not None and status_code not in {400, 422}:
        return "unknown"
    msg = f"{message or ''} {hint or ''}".lower().strip()
    if not msg or msg in {f"model gateway http {status_code}", "model transport failed"}:
        return "unknown"

    non_capability_markers = (
        "context_length", "context length", "maximum context", "max_tokens",
        "token limit", "too many tokens", "too long", "exceeds the limit",
        "image_url", "multimodal", "vision", "consecutive", "must alternate",
        "content_filter", "rate_limit", "rate limit", "quota",
        "invalid argument", "invalid arguments", "invalid parameter",
        "missing required", "argument validation", "json decode",
    )
    if any(marker in msg for marker in non_capability_markers):
        return "bad_request"

    cjk_reject_markers = (
        "不支持工具", "不支持函数调用", "不支持function", "不支持 function",
        "不支持tool", "不支持 tool", "未开启工具", "未启用工具", "不支持工具调用",
    )
    if any(marker in msg for marker in cjk_reject_markers):
        return "capability_rejected"

    has_tool_subject = any(
        token in msg
        for token in ("tool", "function", "tool_choice", "function_call", "tool_call")
    )
    has_capability_reject = any(
        token in msg
        for token in (
            "not support", "unsupported", "does not support", "unknown field",
            "unrecognized", "extra_forbidden", "cannot use", "does not accept",
            "disabled", "not allowed", "not enabled", "not implemented",
            "auto-tool-choice", "tool-call-parser", "tool_call_parser",
        )
    )
    if has_tool_subject and has_capability_reject:
        return "capability_rejected"
    return "bad_request" if status_code in {400, 422} else "unknown"


def _looks_like_json_literal(text: str) -> bool:
    if text[:1] in '{["':
        return True
    if text in {"true", "false", "null"}:
        return True
    body = text[1:] if text[:1] == "-" else text
    return bool(body) and body[0].isdigit()


def coerce_value_with_schema(
    raw: str,
    param_schema: Mapping[str, Any] | None = None,
) -> Any:
    """Schema-driven coercion for XML text tool parameter values.

    When ``param_schema`` declares ``type == "string"``, values such as ``"123"``,
    ``"001"``, ``"true"``, or ``"null"`` stay strings instead of being coerced
    into ints/bools and rejected by strict tool argument validators.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    declared_type = ""
    if isinstance(param_schema, Mapping):
        declared_type = str(param_schema.get("type") or "").strip().lower()

    if declared_type == "string":
        # Strip one pair of explicit JSON string quotes only when the model
        # wrapped a plain string literal like `"foo"`.
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            try:
                decoded = json.loads(text)
                if isinstance(decoded, str):
                    return decoded
            except json.JSONDecodeError:
                pass
        return text

    if declared_type == "integer":
        try:
            parsed = json.loads(text)
            if isinstance(parsed, int) and not isinstance(parsed, bool):
                return parsed
            if isinstance(parsed, float) and parsed.is_integer():
                return int(parsed)
        except json.JSONDecodeError:
            pass
        return text

    if declared_type == "number":
        try:
            parsed = json.loads(text)
            if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
                return int(parsed) if isinstance(parsed, float) and parsed.is_integer() else parsed
        except json.JSONDecodeError:
            pass
        return text

    if declared_type == "boolean":
        lowered = text.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        return text

    if declared_type in {"array", "object"}:
        try:
            parsed = json.loads(text)
            if (declared_type == "array" and isinstance(parsed, list)) or (
                declared_type == "object" and isinstance(parsed, dict)
            ):
                return parsed
        except json.JSONDecodeError:
            pass
        return text

    # Legacy schema-less heuristic fallback for callers that do not pass tool schemas.
    if not _looks_like_json_literal(text):
        return text
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if value is None:
        return ""
    return value
