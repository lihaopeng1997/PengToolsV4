# -*- coding: utf-8 -*-
"""Zero-dependency offline weighted token estimator with online prompt_tokens calibration."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from .context import TokenEstimate


_MIN_CALIBRATION_RATIO = 0.8
_MAX_CALIBRATION_RATIO = 1.8
_PER_MESSAGE_OVERHEAD = 4

DEFAULT_MODEL_CONTEXT_WINDOW_TOKENS = 128_000
MIN_CONTEXT_WINDOW_TOKENS = 4_096
MAX_CONTEXT_WINDOW_TOKENS = 2_000_000

_WINDOW_HINT_K = re.compile(r"(?:^|[-_/\s:])(\d{2,4})k(?:$|[-_/\s:])", re.I)
_WINDOW_HINT_M = re.compile(r"(?:^|[-_/\s:])([12])m(?:$|[-_/\s:])", re.I)
_SERVER_MAX_CTX_PATTERNS = (
    re.compile(r"maximum\s+context\s+length\s*(?:is|of|:|=)?\s*(\d{4,7})\s*tokens?", re.I),
    re.compile(r"max[_ ]?(?:model|context)[_ ]?(?:len|length|tokens)\s*(?:is|of|:|=)?\s*(\d{4,7})", re.I),
    re.compile(r"context\s+(?:window|limit)\s*(?:is|of|:|=)?\s*(\d{4,7})", re.I),
    re.compile(r"最大上下文(?:长度|窗口)?[^\d]{0,8}(\d{4,7})", re.I),
)
_OVERFLOW_KEYWORDS = (
    "maximum context length",
    "context_length_exceeded",
    "context length",
    "context window",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "exceeds the maximum",
    "max_model_len",
    "上下文长度",
    "超过最大长度",
    "超过模型上下文",
)


def normalize_context_window_tokens(value: Any) -> int:
    """Normalize an optional model context-window token count (0 = auto-detect)."""
    if value in (None, "", 0, False):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    if parsed <= 0:
        return 0
    return max(MIN_CONTEXT_WINDOW_TOKENS, min(MAX_CONTEXT_WINDOW_TOKENS, parsed))


def infer_context_window_tokens(model_name: str = "", configured: Any = None) -> tuple[int, bool]:
    """Return ``(context_window_tokens, explicitly_configured)`` for a model profile."""
    explicit = normalize_context_window_tokens(configured)
    if explicit > 0:
        return explicit, True
    name = str(model_name or "").strip().lower()
    if name:
        m_match = _WINDOW_HINT_M.search(name)
        if m_match:
            return int(m_match.group(1)) * 1_000_000, False
        k_match = _WINDOW_HINT_K.search(name)
        if k_match:
            k_val = int(k_match.group(1))
            if 4 <= k_val <= 2000:
                return k_val * 1_000, False
        if any(tag in name for tag in ("gemini-2", "gemini-1.5", "gemini-2.5")):
            return 1_000_000, False
        if any(tag in name for tag in ("claude-3", "claude-4", "claude-sonnet", "claude-opus", "claude-haiku")):
            return 200_000, False
        if any(tag in name for tag in ("qwen3", "qwen2.5", "qianwen", "qwen", "deepseek", "gpt-4o", "gpt-4.1", "gpt-5", "glm-4", "kimi", "moonshot")):
            return DEFAULT_MODEL_CONTEXT_WINDOW_TOKENS, False
    return DEFAULT_MODEL_CONTEXT_WINDOW_TOKENS, False


def is_context_overflow_hint(status_code: int | None, error_text: str = "", hint: str = "") -> bool:
    """Detect gateway HTTP 400/413/422 errors caused by exceeding the model context window."""
    if status_code not in (400, 413, 422):
        return False
    combined = f"{error_text or ''} {hint or ''}".lower()
    return any(keyword in combined for keyword in _OVERFLOW_KEYWORDS)


def parse_context_length_from_error(text: str) -> int | None:
    """Extract an explicit token ceiling from a gateway context-overflow message if present."""
    raw = str(text or "")
    for pattern in _SERVER_MAX_CTX_PATTERNS:
        match = pattern.search(raw)
        if match:
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if MIN_CONTEXT_WINDOW_TOKENS <= value <= MAX_CONTEXT_WINDOW_TOKENS:
                return value
    return None


def format_token_count(tokens: int, *, exact_round: bool = False) -> str:
    """Format token counts cleanly (e.g. ``63.8K``, ``128K``, ``1.0M``)."""
    val = max(0, int(tokens or 0))
    if val >= 1_000_000:
        scaled = val / 1_000_000.0
        if exact_round and abs(scaled - round(scaled)) < 0.05:
            return f"{int(round(scaled))}M"
        return f"{scaled:.1f}M"
    if val >= 1_000:
        scaled = val / 1_000.0
        if exact_round and abs(scaled - round(scaled)) < 0.05:
            return f"{int(round(scaled))}K"
        return f"{scaled:.1f}K"
    return str(val)


def _clamp_ratio(value: float) -> float:
    return max(_MIN_CALIBRATION_RATIO, min(_MAX_CALIBRATION_RATIO, float(value)))


def _stringify_part(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


class WeightedCharTokenEstimator:
    """Zero-external-vocabulary offline conservative token estimator.

    Supports live calibration against real gateway ``usage.prompt_tokens``
    responses while clamping the multiplier to ``[0.8, 1.8]``.
    """

    kind = "offline_weighted_tokens"

    def __init__(self, calibration_ratio: float = 1.0) -> None:
        self._lock = threading.Lock()
        self._ratio = _clamp_ratio(calibration_ratio)
        self._observations = 0

    @property
    def calibration_ratio(self) -> float:
        with self._lock:
            return self._ratio

    @property
    def observations(self) -> int:
        with self._lock:
            return self._observations

    def estimate_text(self, text: str) -> int:
        raw = str(text or "")
        if not raw:
            return 0
        cjk = sum(1 for ch in raw if "\u4e00" <= ch <= "\u9fff")
        utf8_len = len(raw.encode("utf-8", errors="ignore"))
        other_bytes = max(0, utf8_len - cjk * 3)
        raw_tokens = int(cjk * 0.75 + other_bytes * 0.32) + _PER_MESSAGE_OVERHEAD
        with self._lock:
            ratio = self._ratio
        return max(1, int(raw_tokens * ratio))

    def estimate_message(self, message: Mapping[str, Any]) -> int:
        if not isinstance(message, Mapping):
            return _PER_MESSAGE_OVERHEAD
        total = _PER_MESSAGE_OVERHEAD
        role = str(message.get("role") or "")
        if role:
            total += 1
        content = message.get("content")
        if isinstance(content, str):
            total += self.estimate_text(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping) and part.get("type") == "image_url":
                    # Fixed conservative image tile allowance instead of counting base64 bytes.
                    total += 512
                else:
                    total += self.estimate_text(_stringify_part(part))
        elif content is not None:
            total += self.estimate_text(_stringify_part(content))
        tool_calls = message.get("tool_calls")
        if tool_calls:
            total += self.estimate_text(_stringify_part(tool_calls))
        if message.get("tool_call_id"):
            total += 2
        return total

    def breakdown_request(
        self,
        system_prompt: Any,
        messages: Sequence[Mapping[str, Any]],
        tools: Any,
    ) -> dict[str, int | float | bool]:
        """Return token breakdown split between instructions+tools and conversation."""
        instructions = 0
        if system_prompt:
            instructions += self.estimate_text(_stringify_part(system_prompt))
        if tools:
            instructions += self.estimate_text(_stringify_part(tools))
        conversation = 0
        for msg in messages or ():
            conversation += self.estimate_message(msg)
        with self._lock:
            ratio = self._ratio
            calibrated = self._observations > 0
        return {
            "instructions_tokens": max(0, int(instructions)),
            "conversation_tokens": max(0, int(conversation)),
            "total_tokens": max(0, int(instructions + conversation)),
            "calibration_ratio": round(ratio, 3),
            "calibrated": calibrated,
        }

    def estimate_request(
        self,
        system_prompt: Any,
        messages: Sequence[Mapping[str, Any]],
        tools: Any,
    ) -> TokenEstimate:
        parts = self.breakdown_request(system_prompt, messages, tools)
        return TokenEstimate(tokens=int(parts["total_tokens"]), kind=self.kind)

    def calibrate(self, estimated_tokens: int, actual_prompt_tokens: int) -> float:
        """Adjust ratio using exponential moving average against gateway prompt_tokens."""
        if (
            isinstance(estimated_tokens, bool)
            or isinstance(actual_prompt_tokens, bool)
            or not isinstance(estimated_tokens, int)
            or not isinstance(actual_prompt_tokens, int)
            or estimated_tokens <= 0
            or actual_prompt_tokens <= 0
        ):
            return self.calibration_ratio
        with self._lock:
            unscaled_estimate = estimated_tokens / self._ratio if self._ratio > 0 else float(estimated_tokens)
            if unscaled_estimate <= 0:
                return self._ratio
            observed = _clamp_ratio(actual_prompt_tokens / unscaled_estimate)
            if self._observations == 0:
                self._ratio = _clamp_ratio(0.6 * self._ratio + 0.4 * observed)
            else:
                self._ratio = _clamp_ratio(0.7 * self._ratio + 0.3 * observed)
            self._observations += 1
            return self._ratio


__all__ = [
    "DEFAULT_MODEL_CONTEXT_WINDOW_TOKENS",
    "MAX_CONTEXT_WINDOW_TOKENS",
    "MIN_CONTEXT_WINDOW_TOKENS",
    "WeightedCharTokenEstimator",
    "format_token_count",
    "infer_context_window_tokens",
    "is_context_overflow_hint",
    "normalize_context_window_tokens",
    "parse_context_length_from_error",
]
