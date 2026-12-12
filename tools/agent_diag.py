# -*- coding: utf-8 -*-
"""内网 Agent / 数据助手诊断日志。

只记事件名、耗时、工具名、状态码和计数。不记 Token、密码、SQL、文件正文、模型回复。
写失败时静默，不影响查询。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import threading
import time

_LOG_NAME = 'agent_diag.log'
_LOG_DIR = None
_LOCK = threading.Lock()
MAX_LOG_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 2
DIAGNOSTIC_VERSION = 'agent-20261023-v3'
_NUMERIC_FIELDS = frozenset('elapsed_ms turn_index sequence offset char_count total_chars text_chars reasoning_chars answer_chars tools native_calls recovered parsed returned schema_count schema_index keyword_len deadline_seconds request_bytes messages chunks received_bytes idle_ms retry input_chars output_tokens queries max_input_chars max_tokens'.split())
_BOOL_FIELDS = frozenset(('ok', 'has_more', 'done', 'eof', 'cancelled', 'verified'))
_NUMERIC_FIELDS = _NUMERIC_FIELDS | {'input_estimate', 'limit_bytes', 'messages_kept', 'messages_dropped', 'idle_timeout_seconds', 'argument_bytes', 'completed_steps', 'tools_so_far', 'cont_count', 'status_code'}
_BOOL_FIELDS = _BOOL_FIELDS | {'dispatched', 'will_retry', 'length_signaled', 'announced', 'id_synthesized', 'reasoning_truncated'}
_TOOLS = frozenset('list_dir find_files read_file read_image search_code write_file edit_file delete_file create_ppt run_test run_svn search_objects describe_object query_readonly redis_read mongo_read request_clarification'.split())
_ENUM_FIELDS = {
    'capability': {'native_tools', 'strict_json', 'text_only', 'unknown'},
    'provider': {'intranet', 'deepseek', 'oracle', 'mysql', 'oceanbase_mysql', 'oceanbase_oracle', 'mongodb', 'redis', 'dameng'},
    'domain': {'programming', 'data_center'},
    'stage': {'open', 'stream', 'finalize', 'completed', 'failed', 'cancelled', 'unknown'},
    'failure_kind': {'tool_argument_bytes', 'output_length', 'large_file_arguments', 'missing_tool_name', 'missing_terminal', 'invalid_arguments'},
    'failure_stage': {'arguments', 'sql_policy', 'connection', 'driver', 'projection', 'unknown'},
    'status': {'created', 'running', 'model_pending', 'tool_running', 'completed', 'failed', 'timeout', 'cancelled', 'budget_exhausted', 'needs_clarification', 'policy_blocked', 'ready', 'blocked', 'deferred'},
    'finish_reason': {'stop', 'tool_calls', 'function_call', 'length', 'max_tokens', 'content_filter'},
    'reason': {'time', 'bytes', 'input_chars', 'output_tokens', 'model_turns', 'tool_calls', 'queries', 'final_request_input_bytes', 'context_anchors_too_large', 'incomplete_history', 'REPEATED_TOOL_CALL'},
}
_ENUM_FIELDS['reason'].update({'auto_compacted', 'memory_compacted', 'memory_omitted',
                             'within_application_budget_window_unknown', 'within_known_input_budget',
                             'trimmed_to_application_budget_window_unknown', 'trimmed_to_known_input_budget',
                             'invalid_input', 'estimator_error', 'estimator_inconsistent',
                             'parse_failed', 'tool_rejected', 'empty_output',
                             'USER_CANCELLED_PLAN', 'USER_DECLINED_ACTION', 'USER_DECLINED_FILE_CHANGE'})
_CODES = frozenset('OK CANCELLED TIMEOUT QUERY_TIMEOUT QUERY_FAILED CONNECTOR_UNAVAILABLE CONNECTION_FAILED CAPABILITY_UNAVAILABLE POLICY_DENIED ARGUMENT_INVALID INVALID_TOOL_ARGUMENTS UNKNOWN_TOOL TOOL_FAILED TOOL_EXECUTION_FAILED TOOL_CALL_CONFLICT TOOL_CALL_INCOMPLETE INCOMPLETE_ANSWER MODEL_FAILED MODEL_TIMEOUT MODEL_PROTOCOL_ERROR MODEL_TRANSPORT_ERROR RUNTIME_FAILED SCOPE_DENIED SQL_INVALID MULTI_STATEMENT DIALECT_UNSUPPORTED PROFILE_CHANGED QUERY_OWNER_PENDING QUERY_OWNER_FAILED READONLY_UNVERIFIED SQL_POLICY_DENIED RESULT_REDACTION_FAILED REPEATED_TOOL_CALL REQUEST_INPUT_LIMIT_EXCEEDED'.split())
_NUMERIC_FIELDS |= {
    'model_ms', 'tool_ms', 'model_turns', 'tool_runs', 'failed_tools', 'format_retries',
    'verification_retries', 'context_retries', 'continuations',
}
_CODES |= {'WORKBENCH_UNVERIFIED', 'REPEATED_TOOL_FAILURE', 'REPEATED_CALL', 'PLAN_REQUIRED',
           'PLAN_APPROVED', 'USER_CANCELLED_PLAN', 'NOT_STARTED'}
_CODES |= {'CONNECT_FAILED', 'PROFILE_UNAVAILABLE', 'PROFILE_MISMATCH', 'SECRET_UNAVAILABLE',
           'READONLY_INIT_FAILED', 'READONLY_DRIVER_CALL_FAILED', 'READONLY_QUERY_FAILED',
           'READ_GUARD_NOT_READY', 'SESSION_NOT_FOUND', 'STALE_RESULT', 'STALE_GENERATION',
           'REPEATED_QUERY_BLOCKED', 'REPEATED_QUERY_FAILURE', 'USER_DECLINED_FILE_CHANGE',
           'USER_DECLINED_ACTION', 'MODEL_RESPONSE_INTERRUPTED', 'ARTIFACT_INCOMPLETE'}


def _safe_fields(fields: dict) -> dict:
    """Allow only counters and known labels. Never serialize arbitrary payloads."""
    safe = {}
    for key, value in fields.items():
        if key in _NUMERIC_FIELDS and type(value) in (int, float) and math.isfinite(value):
            safe[key] = value
        elif key in _BOOL_FIELDS and type(value) is bool:
            safe[key] = value
        elif key in ('run_id', 'task') and isinstance(value, str) and value:
            safe[key] = hashlib.sha256(value.encode('utf-8')).hexdigest()[:12]
        elif key in ('tool', 'name') and isinstance(value, str):
            safe[key] = value if value in _TOOLS else 'other'
        elif key in _ENUM_FIELDS and isinstance(value, str):
            safe[key] = value if value in _ENUM_FIELDS[key] else 'other'
        elif key in ('code', 'first_error_code') and isinstance(value, str):
            if value in _CODES:
                safe[key] = value
            elif ':' in value:
                prefix, suffix = value.split(':', 1)
                safe[key] = prefix if prefix in _CODES else 'OTHER'
                if 'error_type' not in safe and re.fullmatch(
                    r'[A-Za-z_]{1,64}(?:Error|Exceeded|Cancelled|Exception|Timeout)', suffix
                ):
                    safe['error_type'] = suffix
            else:
                safe[key] = 'OTHER'
        elif key == 'error_type' and isinstance(value, str):
            # Callers pass type(error).__name__, never exception text.
            safe[key] = value if re.fullmatch(r'[A-Za-z_]{1,64}(?:Error|Exceeded|Cancelled|Exception|Timeout)', value) else 'OtherError'
    return safe


def set_log_dir(path: str | None) -> None:
    global _LOG_DIR
    _LOG_DIR = path


def _resolve_log_dir() -> str:
    if _LOG_DIR:
        return _LOG_DIR
    try:
        from config import local_data_dir
        base = local_data_dir()
    except Exception:
        base = os.path.join(os.getcwd(), 'data')
    return os.path.join(base, 'logs')


def log_file_path() -> str:
    return os.path.join(_resolve_log_dir(), _LOG_NAME)


def log_agent_event(event: str, **fields) -> None:
    try:
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', event):
            return
        log_dir = _resolve_log_dir()
        record = {'time': datetime.datetime.now().astimezone().isoformat(timespec='milliseconds'),
                  'version': DIAGNOSTIC_VERSION, 'pid': os.getpid(), 'thread': threading.get_ident(),
                  'event': event, **_safe_fields(fields)}
        line = json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n'
        path = os.path.join(log_dir, _LOG_NAME)
        with _LOCK:
            os.makedirs(log_dir, exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) + len(line.encode('utf-8')) > MAX_LOG_BYTES:
                for index in range(LOG_BACKUPS, 0, -1):
                    source = path if index == 1 else f'{path}.{index - 1}'
                    if os.path.exists(source):
                        os.replace(source, f'{path}.{index}')
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(line)
    except Exception:
        pass


class AgentRunDiagnostics:
    """One runner's counters. Do not retain event payloads or model/tool arguments."""

    def __init__(self, run_id: str, domain: str):
        self.run_id = run_id
        self.domain = domain
        self.started = time.monotonic()
        self.model_seconds = 0.0
        self.tool_seconds = 0.0
        self.model_turns = 0
        self.tool_runs = 0
        self.failed_tools = 0
        self.format_retries = 0
        self.verification_retries = 0
        self.context_retries = 0
        self.continuations = 0
        self._tool_start = None

    def record(self, event):
        kind = event.event_type
        if kind in {'model_text_delta', 'model_reasoning_delta', 'budget', 'tool_call'}:
            return
        info = event.payload
        now = time.monotonic()
        terminal = kind in {'final', 'failed', 'cancelled', 'budget_exhausted', 'needs_clarification'}
        if kind == 'turn_started':
            self.model_turns += 1
        elif kind == 'tool_started':
            self.tool_runs += 1
            self._tool_start = now
        elif kind == 'tool_format_error' and info.get('will_retry'):
            self.format_retries += 1
        # Tools run synchronously. Include approval wait, but not cached results or denials before dispatch.
        if (kind == 'tool_result' or terminal) and self._tool_start is not None:
            self.tool_seconds += now - self._tool_start
            self.failed_tools += int(kind == 'tool_result' and info.get('ok') is False)
            self._tool_start = None
        metrics = {}
        if terminal and self.domain == 'programming':
            metrics = dict(
                model_ms=round(self.model_seconds * 1000), tool_ms=round(self.tool_seconds * 1000),
                model_turns=self.model_turns, tool_runs=self.tool_runs, failed_tools=self.failed_tools,
                format_retries=self.format_retries, verification_retries=self.verification_retries,
                context_retries=self.context_retries, continuations=self.continuations,
            )
        log_agent_event(
            kind, run_id=self.run_id, domain=self.domain,
            sequence=event.sequence, turn_index=info.get('turn_index'),
            tool=info.get('tool_name') or info.get('name'), ok=info.get('ok'),
            code=info.get('code') or info.get('error'),
            status=info.get('status'), reason=info.get('error'), verified=info.get('verified'),
            failure_kind=info.get('failure_kind'), stage=info.get('stage'),
            finish_reason=info.get('finish_reason'), argument_bytes=info.get('argument_bytes'),
            retry=info.get('retry'), completed_steps=info.get('completed_steps'),
            dispatched=info.get('dispatched'), will_retry=info.get('will_retry'),
            length_signaled=info.get('length_signaled'), failure_stage=info.get('failure_stage'),
            first_error_code=info.get('first_error_code'), elapsed_ms=int((now - self.started) * 1000),
            **metrics,
        )
