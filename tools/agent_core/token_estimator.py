# -*- coding: utf-8 -*-
"""Zero-dependency offline weighted token estimator with online prompt_tokens calibration."""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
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
    re.compile(r"range\s+of\s+input\s+length\s+should\s+be\s*\[\s*\d+\s*,\s*(\d{4,7})\s*\]", re.I),
    re.compile(r"(?:input|prompt)\s+(?:length|tokens?)\s*(?:\(\d+\))?\s*exceeds?\s*(?:the\s+)?(?:maximum|limit|max)?\s*[\(:=]?\s*(\d{4,7})", re.I),
    re.compile(r"最大上下文(?:长度|窗口)?[^\d]{0,8}(\d{4,7})", re.I),
    re.compile(r"(?:输入|上下文)?(?:最大|上限)[^\d]{0,8}(\d{4,7})\s*tokens?", re.I),
)
_OVERFLOW_KEYWORDS = (
    "maximum context length",
    "context_length_exceeded",
    "context length",
    "context window",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "range of input length",
    "input length",
    "token limit",
    "tokens limit",
    "exceeds the maximum",
    "exceeds maximum",
    "exceeds limit",
    "length limit",
    "max_model_len",
    "max_tokens is too large",
    "max_tokens must be",
    "reduce the length",
    "reduce your prompt",
    "payload too large",
    "request entity too large",
    "string_above_max_length",
    "上下文长度",
    "超过最大长度",
    "超过模型上下文",
    "超出最大",
    "长度超限",
    "超出限制",
    "请求体过大",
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
    if status_code == 413:
        return True
    if status_code not in (400, 422):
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


def _count_text_units(text: str) -> tuple[int, int]:
    """Return ``(cjk_chars, non_cjk_utf8_bytes)`` in O(len(text)) without per-chunk overhead."""
    raw = str(text or "")
    if not raw:
        return 0, 0
    cjk = sum(1 for ch in raw if "\u4e00" <= ch <= "\u9fff")
    utf8_len = len(raw.encode("utf-8", errors="ignore"))
    other_bytes = max(0, utf8_len - cjk * 3)
    return cjk, other_bytes


def _units_to_tokens(cjk: int, other_bytes: int, ratio: float = 1.0) -> int:
    if cjk <= 0 and other_bytes <= 0:
        return 0
    raw_tokens = (cjk * 0.75 + other_bytes * 0.32) * _clamp_ratio(ratio)
    return max(1, int(round(raw_tokens)))


def _extract_completion_tokens(usage: Any) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    for key in ("completion_tokens", "output_tokens"):
        val = usage.get(key)
        if isinstance(val, bool) or val is None:
            continue
        try:
            parsed = int(val)
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            return parsed
    return None


def normalize_perf_stats(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize persisted/wire token-speed metrics, or return ``None``."""
    if not isinstance(raw, Mapping):
        return None
    raw_tokens = raw.get("output_tokens")
    raw_tps = raw.get("tokens_per_sec")
    if isinstance(raw_tokens, bool) or isinstance(raw_tps, bool):
        return None
    try:
        output_tokens = int(raw_tokens)
        tokens_per_sec = float(raw_tps)
    except (TypeError, ValueError):
        return None
    if output_tokens <= 0 or not math.isfinite(tokens_per_sec) or tokens_per_sec < 0.0:
        return None
    try:
        ttft_ms = int(raw.get("ttft_ms") or 0)
    except (TypeError, ValueError):
        ttft_ms = 0
    try:
        elapsed_ms = int(raw.get("elapsed_ms") or 0)
    except (TypeError, ValueError):
        elapsed_ms = 0
    try:
        turns = int(raw.get("turns") or 1)
    except (TypeError, ValueError):
        turns = 1
    normalized: dict[str, Any] = {
        "tokens_per_sec": round(min(99_999.9, max(0.0, tokens_per_sec)), 1),
        "output_tokens": max(1, min(100_000_000, output_tokens)),
        "ttft_ms": max(0, min(86_400_000, ttft_ms)),
        "elapsed_ms": max(0, min(86_400_000, elapsed_ms)),
        "exact": bool(raw.get("exact")),
    }
    if turns > 1:
        normalized["turns"] = min(1000, turns)
    return normalized


def format_perf_stats(
    stats: Mapping[str, Any] | None,
    *,
    zh: bool = True,
    live: bool = False,
) -> tuple[str, str]:
    """Return ``(compact_badge_text, detailed_tooltip_text)`` for chat bubble footers."""
    clean = normalize_perf_stats(stats)
    if clean is None:
        return "", ""
    tps = float(clean["tokens_per_sec"])
    out_tok = int(clean["output_tokens"])
    ttft_ms = int(clean["ttft_ms"])
    elapsed_ms = int(clean["elapsed_ms"])
    exact = bool(clean["exact"])
    turns = int(clean.get("turns") or 1)

    tok_prefix = "" if exact else "~"
    tok_display = format_token_count(out_tok)
    parts = [f"⚡ {tps:.1f} tok/s", f"{tok_prefix}{tok_display} tokens"]
    if ttft_ms >= 100:
        ttft_s = ttft_ms / 1000.0
        parts.append(f"首字 {ttft_s:.1f}s" if zh else f"TTFT {ttft_s:.1f}s")
    elif ttft_ms > 0:
        parts.append("首字 <0.1s" if zh else "TTFT <0.1s")
    badge = " · ".join(parts)

    lines: list[str] = []
    if zh:
        live_tag = "（实时流式）" if live else ""
        lines.append(f"生成速度：{tps:.1f} tok/s{live_tag}")
        source_tag = "网关精确统计" if exact else "本地加权估算"
        lines.append(f"输出 Token：{out_tok:,} tokens（{source_tag}）")
        if ttft_ms > 0:
            lines.append(f"首字延迟 (TTFT)：{ttft_ms / 1000.0:.2f} s")
        if elapsed_ms > 0:
            turn_note = f"（{turns} 轮模型生成累计，不含工具执行耗时）" if turns > 1 else "（纯模型生成耗时）"
            lines.append(f"模型耗时：{elapsed_ms / 1000.0:.2f} s{turn_note}")
    else:
        live_tag = " (live)" if live else ""
        lines.append(f"Generation speed: {tps:.1f} tok/s{live_tag}")
        source_tag = "gateway usage" if exact else "local weighted estimate"
        lines.append(f"Output tokens: {out_tok:,} ({source_tag})")
        if ttft_ms > 0:
            lines.append(f"Time to first token (TTFT): {ttft_ms / 1000.0:.2f} s")
        if elapsed_ms > 0:
            turn_note = f" ({turns} model turns, excluding tool execution)" if turns > 1 else " (model generation time)"
            lines.append(f"Model time: {elapsed_ms / 1000.0:.2f} s{turn_note}")
    return badge, "\n".join(lines)


class TokenSpeedTracker:
    """Thread-safe token generation speed tracker for single-turn and multi-turn runs.

    Measures true model decode speed (``tok/s``) and TTFT across one or more
    model turns while excluding non-model time such as local tool execution.
    """

    def __init__(
        self,
        *,
        estimator: Any = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._estimator = estimator
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._first_ttft_ms: int | None = None
        self._completed_output_tokens = 0
        self._completed_decode_s = 0.0
        self._completed_elapsed_s = 0.0
        self._completed_turns = 0
        self._exact_turns = 0

        self._turn_active = False
        self._turn_started_at: float | None = None
        self._turn_first_token_at: float | None = None
        self._turn_last_token_at: float | None = None
        self._turn_cjk = 0
        self._turn_other_bytes = 0
        self._turn_usage_tokens: int | None = None
        self._turn_saw_text = False
        self._turn_saw_reasoning = False
        self._turn_saw_tool_args = False

    def _ratio(self) -> float:
        raw = getattr(self._estimator, "calibration_ratio", 1.0)
        try:
            return _clamp_ratio(float(raw))
        except (TypeError, ValueError):
            return 1.0

    def _reset_turn_locked(self) -> None:
        self._turn_active = False
        self._turn_started_at = None
        self._turn_first_token_at = None
        self._turn_last_token_at = None
        self._turn_cjk = 0
        self._turn_other_bytes = 0
        self._turn_usage_tokens = None
        self._turn_saw_text = False
        self._turn_saw_reasoning = False
        self._turn_saw_tool_args = False

    def begin_turn(self) -> None:
        with self._lock:
            now = float(self._clock())
            self._reset_turn_locked()
            self._turn_active = True
            self._turn_started_at = now

    def note_delta(self, text: str, *, kind: str = "text") -> None:
        raw = str(text or "")
        if not raw:
            return
        cjk, other_bytes = _count_text_units(raw)
        kind_key = str(kind or "text").strip().lower()
        with self._lock:
            now = float(self._clock())
            if not self._turn_active or self._turn_started_at is None:
                self._reset_turn_locked()
                self._turn_active = True
                self._turn_started_at = now
            if self._turn_first_token_at is None:
                self._turn_first_token_at = now
                if self._first_ttft_ms is None:
                    self._first_ttft_ms = max(0, int(round((now - self._turn_started_at) * 1000.0)))
            self._turn_last_token_at = now
            self._turn_cjk += cjk
            self._turn_other_bytes += other_bytes
            if kind_key == "reasoning":
                self._turn_saw_reasoning = True
            elif kind_key == "tool_args":
                self._turn_saw_tool_args = True
            else:
                self._turn_saw_text = True

    def note_usage(self, usage: Mapping[str, Any] | None) -> None:
        parsed = _extract_completion_tokens(usage)
        if parsed is None:
            return
        with self._lock:
            if not self._turn_active:
                return
            self._turn_usage_tokens = max(parsed, self._turn_usage_tokens or 0)

    def finish_turn(
        self,
        *,
        usage: Mapping[str, Any] | None = None,
        streamed_usage_tokens: int | None = None,
        fallback_text: str = "",
        fallback_reasoning: str = "",
        fallback_tool_args_bytes: int = 0,
    ) -> dict[str, Any] | None:
        with self._lock:
            if not self._turn_active or self._turn_started_at is None:
                return self._snapshot_locked(live=False)
            now = float(self._clock())
            exact_tokens = _extract_completion_tokens(usage)
            if exact_tokens is None and not isinstance(streamed_usage_tokens, bool) and streamed_usage_tokens:
                try:
                    cand = int(streamed_usage_tokens)
                    if cand > 0:
                        exact_tokens = cand
                except (TypeError, ValueError):
                    pass
            if exact_tokens is None and self._turn_usage_tokens:
                exact_tokens = self._turn_usage_tokens

            if exact_tokens is not None:
                turn_tokens = exact_tokens
                turn_exact = True
            else:
                cjk = self._turn_cjk
                other_bytes = self._turn_other_bytes
                if not self._turn_saw_text and fallback_text:
                    fc, fo = _count_text_units(fallback_text)
                    cjk += fc
                    other_bytes += fo
                if not self._turn_saw_reasoning and fallback_reasoning:
                    fc, fo = _count_text_units(fallback_reasoning)
                    cjk += fc
                    other_bytes += fo
                if not self._turn_saw_tool_args and fallback_tool_args_bytes > 0:
                    other_bytes += int(fallback_tool_args_bytes)
                turn_tokens = _units_to_tokens(cjk, other_bytes, self._ratio())
                turn_exact = False

            if turn_tokens > 0:
                if self._turn_first_token_at is not None and self._turn_last_token_at is not None:
                    turn_end = max(self._turn_started_at, self._turn_last_token_at)
                    turn_total_s = max(0.0, turn_end - self._turn_started_at)
                    raw_decode_s = max(0.0, turn_end - self._turn_first_token_at)
                    turn_decode_s = raw_decode_s if raw_decode_s >= 0.08 else max(0.05, turn_total_s)
                else:
                    turn_total_s = max(0.0, now - self._turn_started_at)
                    if self._first_ttft_ms is None:
                        self._first_ttft_ms = max(0, int(round(turn_total_s * 1000.0)))
                    turn_decode_s = max(0.05, turn_total_s)
                self._completed_output_tokens += turn_tokens
                self._completed_decode_s += turn_decode_s
                self._completed_elapsed_s += turn_total_s
                self._completed_turns += 1
                if turn_exact:
                    self._exact_turns += 1

            self._reset_turn_locked()
            return self._snapshot_locked(live=False)

    def snapshot(self, *, live: bool = False) -> dict[str, Any] | None:
        with self._lock:
            return self._snapshot_locked(live=live)

    def _snapshot_locked(self, *, live: bool) -> dict[str, Any] | None:
        total_tokens = self._completed_output_tokens
        total_decode_s = self._completed_decode_s
        total_elapsed_s = self._completed_elapsed_s
        total_turns = self._completed_turns
        exact_turns = self._exact_turns

        if self._turn_active and self._turn_started_at is not None:
            now = float(self._clock())
            if self._turn_usage_tokens is not None:
                live_tokens = self._turn_usage_tokens
                live_exact = True
            else:
                live_tokens = _units_to_tokens(self._turn_cjk, self._turn_other_bytes, self._ratio())
                live_exact = False
            if live_tokens > 0:
                end_ts = now if live else (self._turn_last_token_at or now)
                turn_total_s = max(0.0, end_ts - self._turn_started_at)
                if self._turn_first_token_at is not None:
                    raw_decode_s = max(0.0, end_ts - self._turn_first_token_at)
                    min_floor = 0.08 if live else 0.05
                    turn_decode_s = raw_decode_s if raw_decode_s >= 0.08 else max(min_floor, turn_total_s)
                else:
                    turn_decode_s = max(0.08 if live else 0.05, turn_total_s)
                total_tokens += live_tokens
                total_decode_s += turn_decode_s
                total_elapsed_s += turn_total_s
                total_turns += 1
                if live_exact:
                    exact_turns += 1

        if total_tokens <= 0:
            return None
        tps = total_tokens / max(0.05, total_decode_s)
        return normalize_perf_stats({
            "tokens_per_sec": tps,
            "output_tokens": total_tokens,
            "ttft_ms": int(self._first_ttft_ms or 0),
            "elapsed_ms": int(round(total_elapsed_s * 1000.0)),
            "exact": total_turns > 0 and exact_turns == total_turns,
            "turns": total_turns,
        })


__all__ = [
    "DEFAULT_MODEL_CONTEXT_WINDOW_TOKENS",
    "MAX_CONTEXT_WINDOW_TOKENS",
    "MIN_CONTEXT_WINDOW_TOKENS",
    "TokenSpeedTracker",
    "WeightedCharTokenEstimator",
    "format_perf_stats",
    "format_token_count",
    "infer_context_window_tokens",
    "is_context_overflow_hint",
    "normalize_context_window_tokens",
    "normalize_perf_stats",
    "parse_context_length_from_error",
]
