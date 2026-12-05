"""Automatic, loss-marked request compaction; canonical history is never edited.

The limits here are UTF-8 bytes, not a claim about a model's token window.
System instructions, tool definitions, the latest user request, explicitly
pinned messages and assistant tool-call identities are never abbreviated.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace

from .context import ContextLimits, ContextPlanner, ConservativeTokenEstimator, _strict_json_bytes

# Conservative default ceiling (~24K-30K tokens for mixed CJK/code text) so
# unknown intranet 32K-window models compact before triggering gateway HTTP 400.
DEFAULT_CONTEXT_INPUT_BYTES = 96 * 1024
_CONSTRAINT = re.compile(r'必须|不要|不得|禁止|不能|只能|仅限|保留|要求|\b(?:must|never|only|preserve|do not)\b', re.I)
_RECEIPT_FIELDS = ('ok', 'code', 'error', 'query_id', 'evidence_id', 'tool', 'path',
                   'truncated', 'next_offset', 'start_offset', 'char_count', 'total_chars')


def _excerpt(text: str, byte_limit: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= byte_limit:
        return text
    head = max(0, byte_limit * 2 // 3)
    tail = max(0, byte_limit - head)
    return (raw[:head].decode('utf-8', errors='ignore')
            + '\n[... omitted from this request; full original retained in history ...]\n'
            + (raw[-tail:].decode('utf-8', errors='ignore') if tail else ''))


def _compact_content(content: str, byte_limit: int, *, user: bool = False) -> str:
    if len(_strict_json_bytes(content)) <= byte_limit:
        return content
    raw = content.encode('utf-8')
    receipt = {}
    if not user:
        try:
            payload = json.loads(content)
            if isinstance(payload, dict):
                receipt = {key: payload[key] for key in _RECEIPT_FIELDS if key in payload
                           and type(payload[key]) in (str, bool, int, float, type(None))
                           and len(_strict_json_bytes(payload[key])) <= 512}
        except (ValueError, RecursionError):
            pass
    constraints = ''
    if user:
        # Exact excerpts, never generated instructions or inferred authority.
        lines = [line for line in content.splitlines() if _CONSTRAINT.search(line)]
        constraints = _excerpt('\n'.join(lines), min(4096, byte_limit // 3)) if lines else ''
    payload = {
        'context_compacted': True,
        'original_utf8_bytes': len(raw),
        'original_sha256': hashlib.sha256(raw).hexdigest(),
        'notice': ('Historical excerpts only; omitted text is not available in this request. '
                   'Read source details again when needed. Do not replay completed changes.'),
    }
    if receipt:
        payload['original_receipt'] = receipt
    if constraints:
        payload['constraint_excerpts'] = constraints
    allowance = max(0, byte_limit // 2)
    while True:
        payload['excerpt'] = _excerpt(content, allowance) if allowance else '[content omitted]'
        result = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        # Account for JSON escaping once more when placed inside a message.
        if len(_strict_json_bytes(result)) <= byte_limit:
            return result
        if allowance:
            allowance //= 2
        elif 'constraint_excerpts' in payload:
            payload.pop('constraint_excerpts')
        elif 'original_receipt' in payload:
            payload.pop('original_receipt')
        else:
            return result


class AutoCompactingContextPlanner(ContextPlanner):
    """Hysteresis compaction: trigger at 80% ceiling, compact in one shot to 50% watermark.

    First removes old paired turns/complete exchanges with the ordinary planner
    so subsequent turns enjoy KV-Cache prefix stability. If retained history
    itself is still too large, abbreviates tool observations and older messages
    in a request-only copy without mutating canonical history or the latest user
    request.
    """

    def plan(self, *, system_prompt, messages, tools, pending=False, pinned_indexes=()):
        from .token_estimator import WeightedCharTokenEstimator

        base = super().plan(system_prompt=system_prompt, messages=messages, tools=tools,
                            pending=pending, pinned_indexes=pinned_indexes)
        is_byte_estimator = type(self.estimator) is ConservativeTokenEstimator
        is_weighted_estimator = isinstance(self.estimator, WeightedCharTokenEstimator)
        if (pending or not (is_byte_estimator or is_weighted_estimator)
                or (base.status != 'ready' and base.reason != 'context_anchors_too_large')):
            return base
        ceiling = self._input_budget()
        # Hysteresis trigger: do not compact until usage exceeds 80% of ceiling.
        if base.status == 'ready' and not base.messages_dropped and base.estimate.tokens <= ceiling * 4 // 5:
            return base

        # Leave room for transport-only JSON fields and private continuation.
        reserve = min(32 * 1024, max(0, ceiling // 10)) if is_byte_estimator else max(0, ceiling // 10)
        hard = ContextPlanner(
            replace(self.limits, input_token_limit=max(1, ceiling - reserve)),
            estimator=self.estimator,
        )
        # Compact down to 50% watermark for legacy byte budgets, or 60% watermark
        # for token-window budgets so recently read files are not prematurely evicted.
        soft_target = max(1, (ceiling // 2) if is_byte_estimator else (ceiling * 3 // 5))
        soft = ContextPlanner(
            replace(self.limits, input_token_limit=soft_target),
            estimator=self.estimator,
        )

        def planned(planner, candidate):
            return planner.plan(system_prompt=system_prompt, messages=candidate, tools=tools,
                                pinned_indexes=pinned_indexes)

        def finish(plan, changed=False):
            req_bytes = int(ceiling) if is_byte_estimator else plan.max_request_bytes
            return replace(plan, max_request_bytes=req_bytes,
                           reason='auto_compacted' if changed or plan.messages_dropped else plan.reason)

        compact = planned(soft, messages)
        if compact.status == 'ready':
            return finish(compact)

        pinned = set(pinned_indexes)
        latest_user = next((i for i in range(len(messages) - 1, -1, -1)
                            if messages[i].get('role') == 'user'), None)
        best = planned(hard, messages)
        best_changed = False
        for cap, shorten_users in ((32 * 1024, False), (8 * 1024, True), (2 * 1024, True)):
            candidate = [dict(item) for item in messages]
            changed = False
            for i, message in enumerate(candidate):
                role = message.get('role')
                if (i in pinned or i == latest_user or role == 'system'
                        or message.get('tool_calls') or not isinstance(message.get('content'), str)):
                    continue
                if role == 'user' and not shorten_users:
                    continue
                replacement = _compact_content(message['content'], cap, user=role == 'user')
                changed |= replacement != message['content']
                message['content'] = replacement
            compact = planned(soft, candidate)
            if compact.status == 'ready':
                return finish(compact, changed)
            fallback = planned(hard, candidate)
            if (fallback.status == 'ready'
                    and (best.status != 'ready' or fallback.estimate.tokens < best.estimate.tokens)):
                best, best_changed = fallback, changed
        if best.status == 'ready':
            return finish(best, best_changed)
        # A single latest request, system prompt or immutable call can still
        # exceed the ceiling. Do not hide or reinterpret that live instruction.
        return base if base.status == 'ready' else best

    def downshift_context_window(self, new_window_tokens: int) -> bool:
        """Dynamically shrink the context window after a gateway HTTP 400 overflow."""
        try:
            target = max(8_192, int(new_window_tokens))
        except (TypeError, ValueError):
            return False
        current = self.limits.context_window_tokens or self.limits.input_token_limit
        if target >= current:
            target = max(8_192, int(current * 0.6))
        if target >= current:
            return False
        reserve = min(self.limits.output_reserve_tokens, max(1024, target // 4))
        margin = min(self.limits.safety_margin_tokens, max(512, target // 16))
        new_input = max(2048, target - reserve - margin)
        self.limits = ContextLimits(
            input_token_limit=new_input,
            context_window_tokens=target if self.limits.context_window_tokens is not None else None,
            output_reserve_tokens=reserve,
            safety_margin_tokens=margin,
            adapter_private_reserve_tokens=self.limits.adapter_private_reserve_tokens,
        )
        return True


def default_context_planner(*, input_token_limit: int = DEFAULT_CONTEXT_INPUT_BYTES, output_reserve_tokens=4096):
    return AutoCompactingContextPlanner(ContextLimits(
        input_token_limit=input_token_limit,
        output_reserve_tokens=output_reserve_tokens,
    ))


def token_context_planner(
    *,
    context_window_tokens: int = 128_000,
    output_reserve_tokens: int = 4096,
    safety_margin_tokens: int = 2048,
    window_known: bool = True,
    estimator=None,
) -> AutoCompactingContextPlanner:
    """Create a token-based adaptive context planner backed by ``WeightedCharTokenEstimator``."""
    from .token_estimator import WeightedCharTokenEstimator, normalize_context_window_tokens

    window = normalize_context_window_tokens(context_window_tokens) or 128_000
    reserve = max(1024, min(int(output_reserve_tokens or 4096), window // 4))
    margin = max(512, min(int(safety_margin_tokens or 2048), window // 16))
    input_limit = max(2048, window - reserve - margin)
    est = estimator if estimator is not None else WeightedCharTokenEstimator()
    return AutoCompactingContextPlanner(
        ContextLimits(
            input_token_limit=input_limit,
            context_window_tokens=window if window_known else None,
            output_reserve_tokens=reserve,
            safety_margin_tokens=margin,
        ),
        estimator=est,
    )
