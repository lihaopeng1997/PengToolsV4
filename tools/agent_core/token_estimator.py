# -*- coding: utf-8 -*-
"""Zero-dependency offline weighted token estimator with online prompt_tokens calibration."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from .context import TokenEstimate


_MIN_CALIBRATION_RATIO = 0.8
_MAX_CALIBRATION_RATIO = 1.8
_PER_MESSAGE_OVERHEAD = 4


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

    def estimate_request(
        self,
        system_prompt: Any,
        messages: Sequence[Mapping[str, Any]],
        tools: Any,
    ) -> TokenEstimate:
        tokens = 0
        if system_prompt:
            tokens += self.estimate_text(_stringify_part(system_prompt))
        for msg in messages or ():
            tokens += self.estimate_message(msg)
        if tools:
            tokens += self.estimate_text(_stringify_part(tools))
        return TokenEstimate(tokens=max(0, int(tokens)), kind=self.kind)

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


__all__ = ["WeightedCharTokenEstimator"]
