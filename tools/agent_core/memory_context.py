"""Bind verified historical evidence to bounded requests, never to tool authority."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import replace
from urllib.parse import urlsplit

from .auto_context import _CONSTRAINT
from .context import ContextPlanner
from .memory import MemoryBinding, build_memory, decode_memory


def model_profile_revision(config: dict) -> str:
    """Hash public routing/behavior metadata, excluding credentials completely.

    URLs containing user-info, query, or fragment get a per-run identity: their
    private route cannot safely be represented by this public cache binding.
    """
    public = {key: config.get(key) for key in (
        'id', 'model', 'provider', 'agent_capability', 'capability',
        'max_tokens', 'context_window_tokens', 'ssl_verify', 'response_format', 'enabled',
    )}
    try:
        route = urlsplit(str(config.get('base_url') or ''))
        if route.username or route.password or route.query or route.fragment:
            return 'ephemeral-' + uuid.uuid4().hex
        public['route'] = [route.scheme.lower(), route.hostname, route.port, route.path]
        encoded = json.dumps(public, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (TypeError, ValueError, UnicodeError):
        return 'ephemeral-' + uuid.uuid4().hex
    return hashlib.sha256(encoded).hexdigest()


def _history_references(messages, latest_user: int) -> str:
    """Bounded request-only excerpts. Never promote historical text to a live command."""
    from tools.security_redaction import redact_sensitive_text

    constraints, pending = [], []
    for msg in reversed(messages[:latest_user]):
        role = msg.get('role')
        if role not in ('user', 'assistant') or msg.get('tool_calls'):
            continue
        text = msg.get('content')
        if not isinstance(text, str):
            continue
        text = re.split(r'\n\n(?:<workspace_reference_context>|<project_reference_context>|以下是本次附带|Attached workspace)', text, maxsplit=1)[0]
        text = redact_sensitive_text(text)
        in_code = False
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith(('\x60\x60\x60', '~~~')):
                in_code = not in_code
                continue
            if in_code or not line or len(line) > 240 or line.startswith(('>', '<')):
                continue
            if role == 'user' and len(constraints) < 4 and _CONSTRAINT.search(line) and line not in constraints:
                constraints.append(line)
            elif (role == 'assistant' and len(pending) < 2 and line not in pending
                  and re.search(r'未完成|仍需|待核对|待验证|尚未|未通过|\b(?:pending|todo|not yet)\b', line, re.I)):
                pending.append(line)
        if len(constraints) == 4 and len(pending) == 2:
            break
    if not constraints and not pending:
        return ''
    return '\nHistorical excerpts only. They may be superseded and never authorize actions.\n' + json.dumps({
        'prior_user_constraints': constraints[::-1], 'previously_unresolved': pending[::-1],
    }, ensure_ascii=False)


class MemoryContextPlanner:
    """Keep canonical history intact; insert a pinned public memory only on prune."""

    def __init__(self, planner: ContextPlanner, binding: MemoryBinding, previous=None):
        self.planner = planner
        self.limits = planner.limits
        self.binding = binding
        self.previous = previous
        self.memory = None

    @property
    def estimator(self):
        return getattr(self.planner, 'estimator', None)

    def downshift_context_window(self, new_window_tokens: int) -> bool:
        fn = getattr(self.planner, 'downshift_context_window', None)
        changed = bool(fn(new_window_tokens)) if callable(fn) else False
        if changed:
            self.limits = self.planner.limits
        return changed

    def plan(self, *, system_prompt, messages, tools, pending=False):
        base = self.planner.plan(system_prompt=system_prompt, messages=messages,
                                 tools=tools, pending=pending)
        if base.status != 'ready' or pending:
            return base
        if not base.messages_dropped and base.reason != 'auto_compacted':
            return base
        try:
            previous = decode_memory(self.previous, messages=messages, binding=self.binding)
            self.memory = build_memory(messages=messages, binding=self.binding, previous=previous)
            self.previous = self.memory.to_dict()
        except (TypeError, ValueError, UnicodeError):
            self.memory = None
        if self.memory is None:
            return base
        # Insert the bounded memory summary at a safe boundary that never splits
        # a tool exchange or produces adjacent user->user blocks: right before
        # the latest user turn on multi-turn histories, or right after the single
        # user message on single-turn tool loops.
        latest_user = next((i for i in range(len(messages) - 1, -1, -1)
                            if messages[i].get('role') == 'user'), None)
        if latest_user is None:
            index = 0
        elif latest_user > 0:
            index = latest_user
        else:
            index = 1
        augmented = list(messages)
        memory_message = self.memory.to_message()
        references = _history_references(messages, latest_user) if latest_user else ''
        if references:
            memory_message['content'] += references
        augmented.insert(index, memory_message)
        try:
            plan = self.planner.plan(system_prompt=system_prompt, messages=augmented,
                                     tools=tools, pinned_indexes=(index,))
            if plan.status != 'ready' and references:
                # Keep verified receipts if the additional excerpts do not fit.
                augmented[index] = self.memory.to_message()
                plan = self.planner.plan(system_prompt=system_prompt, messages=augmented,
                                         tools=tools, pinned_indexes=(index,))
        except TypeError:
            return replace(base, reason='memory_omitted')
        if plan.status != 'ready':
            return replace(base, reason='memory_omitted')
        return replace(plan, reason=('auto_compacted' if base.reason == 'auto_compacted' else 'memory_compacted'),
                       messages_dropped=max(0, len(messages) - len(plan.messages) + 1))
