# -*- coding: utf-8 -*-
"""Headless, zero-PyQt deterministic replay harness for Workbench and Data Center Agent runs.

Drives real ``AgentRunner``, ``StreamingModelAdapter`` / ``ProtocolStrategy``,
``ProgrammingToolRegistry``, ``WorkbenchHooks``, ``ShadowCheckpointManager``,
and ``DataCenterAgentRuntime`` entirely offline against scripted transports,
virtual temp workspaces, and mock read-only database executors.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
import re
import tempfile
import urllib.error
from typing import Any, Literal

from .contracts import AgentEventType, AgentTurn, AgentTurnRequest, CancellationToken, ModelDelta, ToolCall
from .model_adapter import ModelAdapter as StreamingModelAdapter, StreamingTransport
from .model_config import AgentModelCapability, AgentModelSnapshot


def _normalize_replay_capability(raw: Any) -> AgentModelCapability:
    if isinstance(raw, AgentModelCapability):
        return raw
    text = str(raw or '').strip().lower()
    if text in {'text_protocol', 'unknown', ''}:
        return AgentModelCapability.UNKNOWN
    if text in {'native_tools', 'native', 'tools'}:
        return AgentModelCapability.NATIVE_TOOLS
    if text in {'strict_json', 'strict', 'json'}:
        return AgentModelCapability.STRICT_JSON
    if text in {'text_only', 'text', 'draft'}:
        return AgentModelCapability.TEXT_ONLY
    return AgentModelCapability.UNKNOWN


class ScriptedStreamingTransport:
    """Deterministic in-memory StreamingTransport for offline SSE & HTTP-error replay."""

    def __init__(self, responses: Sequence[Mapping[str, Any]]) -> None:
        self._responses = [dict(item) for item in responses]
        self._cursor = 0
        self.captured_requests: list[dict[str, Any]] = []

    def stream(
        self,
        body: Mapping[str, Any],
        *,
        cancellation: CancellationToken,
        deadline: float | None = None,
    ) -> Iterator[bytes]:
        payload = dict(body) if isinstance(body, Mapping) else {}
        encoded_body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.captured_requests.append({
            'payload': payload,
            'body_bytes': len(encoded_body),
        })
        if self._cursor >= len(self._responses):
            raise RuntimeError(f'ScriptedStreamingTransport exhausted after {self._cursor} request(s)')
        spec = self._responses[self._cursor]
        self._cursor += 1

        if 'http_error' in spec:
            code = int(spec['http_error'])
            err_body = str(spec.get('body') or '')
            raise urllib.error.HTTPError(
                'http://127.0.0.1/v1/chat/completions',
                code,
                str(spec.get('reason') or f'HTTP {code}'),
                hdrs={},
                fp=io.BytesIO(err_body.encode('utf-8')),
            )

        raw_chunks: list[bytes] = []
        if 'raw_chunks' in spec:
            for item in spec['raw_chunks']:
                raw_chunks.append(item if isinstance(item, bytes) else str(item).encode('utf-8'))
        else:
            frames = list(spec.get('sse_frames') or ())
            chunks_buf = bytearray()
            for frame in frames:
                if isinstance(frame, str):
                    chunks_buf.extend(f'data: {frame}\n\n'.encode('utf-8'))
                else:
                    encoded = json.dumps(frame, ensure_ascii=False, separators=(',', ':'))
                    chunks_buf.extend(f'data: {encoded}\n\n'.encode('utf-8'))
            if spec.get('append_done', True):
                chunks_buf.extend(b'data: [DONE]\n\n')
            chunk_size = int(spec.get('chunk_size') or 0)
            if chunk_size > 0:
                for start in range(0, len(chunks_buf), chunk_size):
                    raw_chunks.append(bytes(chunks_buf[start:start + chunk_size]))
            else:
                raw_chunks.append(bytes(chunks_buf))

        def _iter_chunks() -> Iterator[bytes]:
            for chunk in raw_chunks:
                if cancellation.is_cancelled():
                    return
                yield chunk

        return _iter_chunks()


class ScriptedModelAdapter:
    """Deterministic in-memory ModelAdapter emitting scripted turns & capturing prompts."""

    def __init__(
        self,
        turns: Sequence[Mapping[str, Any] | AgentTurn],
        *,
        capability: AgentModelCapability = AgentModelCapability.UNKNOWN,
        model_id: str = 'replay-model',
        model_config_id: str = 'replay-cfg',
        max_context_tokens: int | None = None,
        on_request=None,
    ) -> None:
        self._turns = list(turns)
        self._cursor = 0
        norm_cap = _normalize_replay_capability(capability)
        self.capability = norm_cap
        self.effective_capability = norm_cap
        self.model_config_id = model_config_id
        self.max_context_tokens = max_context_tokens
        self.snapshot = AgentModelSnapshot(
            model_config_id=model_config_id,
            model=model_id,
            capability=norm_cap,
            timeout_seconds=30.0,
            ssl_verify=False,
        )
        self._on_request = on_request
        self.captured_requests: list[AgentTurnRequest] = []
        self.system_prompt_hashes: list[str] = []

    def complete_turn(self, request: AgentTurnRequest, *, cancellation: CancellationToken, on_delta) -> AgentTurn:
        self.captured_requests.append(request)
        self.system_prompt_hashes.append(
            hashlib.sha256(str(request.system_prompt or '').encode('utf-8')).hexdigest()
        )
        if callable(self._on_request):
            self._on_request(len(self.captured_requests), request, cancellation)
        if cancellation.is_cancelled():
            return AgentTurn(text='', finish_reason='cancelled')
        if self._cursor >= len(self._turns):
            return AgentTurn(text='', finish_reason='stop')
        spec = self._turns[self._cursor]
        self._cursor += 1
        if isinstance(spec, AgentTurn):
            if spec.text and callable(on_delta):
                on_delta(ModelDelta(kind='text', text=spec.text))
            return spec
        if spec.get('cancel_mid_turn'):
            cancellation.cancel('user_cancelled')
        reasoning = str(spec.get('reasoning') or '')
        if reasoning and callable(on_delta):
            on_delta(ModelDelta(kind='reasoning', text=reasoning))
        text = str(spec.get('text') or '')
        if text and callable(on_delta):
            on_delta(ModelDelta(kind='text', text=text))
        raw_calls = spec.get('tool_calls') or ()
        calls = tuple(
            item if isinstance(item, ToolCall) else ToolCall(
                call_id=str(item.get('id') or item.get('call_id') or f'call_{idx}'),
                name=str(item['name']),
                arguments=dict(item.get('arguments') or {}),
            )
            for idx, item in enumerate(raw_calls)
        )
        return AgentTurn(
            text=text,
            tool_calls=calls,
            finish_reason=str(spec.get('finish_reason') or ('tool_calls' if calls else 'stop')),
            usage=dict(spec.get('usage') or {}),
            model_id=str(spec.get('model_id') or self.snapshot.model),
            response_complete=spec.get('response_complete', True),
        )


class VirtualWorkspace:
    """Isolated temporary directory workspace for deterministic replay tests."""

    def __init__(self, initial_files: Mapping[str, str | bytes] | None = None) -> None:
        self._initial_files = dict(initial_files or {})
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self.root: str = ''

    def __enter__(self) -> 'VirtualWorkspace':
        self._tmp = tempfile.TemporaryDirectory(prefix='pengtools_replay_')
        self.root = self._tmp.name
        for rel, content in self._initial_files.items():
            full = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if isinstance(content, bytes):
                with open(full, 'wb') as stream:
                    stream.write(content)
            else:
                with open(full, 'w', encoding='utf-8', newline='') as stream:
                    stream.write(str(content))
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def read(self, rel_path: str) -> str:
        with open(os.path.join(self.root, rel_path), 'r', encoding='utf-8') as stream:
            return stream.read()

    def exists(self, rel_path: str) -> bool:
        return os.path.exists(os.path.join(self.root, rel_path))

    def snapshot(self) -> dict[str, bytes]:
        snap: dict[str, bytes] = {}
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for fname in sorted(filenames):
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, self.root).replace('\\', '/')
                with open(full, 'rb') as stream:
                    snap[rel] = stream.read()
        return snap


class MockReadonlyExecutor:
    """Scripted relational cursor/connection host for offline Data Center replay."""

    def __init__(
        self,
        *,
        provider: str = 'oracle',
        database: str = 'PRODDB',
        schema: str = 'PRPCAR',
        tables: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        sql_rules: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self.provider = provider
        self.database = database
        self.schema = schema
        self.tables = {str(k).upper(): [dict(c) for c in v] for k, v in (tables or {}).items()}
        self.sql_rules = [dict(r) for r in sql_rules]
        self.executed_sqls: list[str] = []

    def execute_sql(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        self.executed_sqls.append(str(sql or ''))
        for rule in self.sql_rules:
            pattern = str(rule.get('match') or '')
            if not pattern or re.search(pattern, sql, re.IGNORECASE | re.DOTALL):
                if rule.get('error'):
                    raise RuntimeError(str(rule['error']))
                cols = [str(c) for c in (rule.get('columns') or ())]
                rows = [tuple(r) for r in (rule.get('rows') or ())]
                return cols, rows
        return ['CNT'], [(0,)]

    def make_metadata_host(self):
        from tools.data_center.contracts import ToolResult

        tables = self.tables
        schema = self.schema

        class _MockMetadataHost:
            def execute(self, call_or_op, arguments: Mapping[str, Any] | None = None, *, context=None, cancellation=None):
                if hasattr(call_or_op, 'name'):
                    op = str(call_or_op.name or '').strip().lower()
                    args = dict(getattr(call_or_op, 'arguments', {}) or {})
                else:
                    op = str(call_or_op or '').strip().lower()
                    args = dict(arguments or {})
                if op in {'list_objects', 'search_objects'}:
                    kw = str(args.get('keyword') or '').strip().upper()
                    items = [
                        {'object_id': f'{schema}.{tbl}', 'schema': schema, 'name': tbl, 'kind': 'TABLE', 'comment': ''}
                        for tbl in sorted(tables)
                        if not kw or kw in tbl
                    ]
                    return ToolResult(ok=True, code='OK', data={'objects': items, 'total': len(items)})
                if op == 'describe_object':
                    name = str(args.get('object_id') or args.get('object_name') or args.get('name') or '').strip().upper()
                    if '.' in name:
                        name = name.split('.')[-1]
                    cols = tables.get(name, [])
                    return ToolResult(
                        ok=True,
                        code='OK',
                        data={'object_id': f'{schema}.{name}', 'schema': schema, 'name': name, 'columns': list(cols)},
                    )
                return ToolResult(ok=True, code='OK', data={})

            def close(self) -> None:
                pass

        return _MockMetadataHost()

    def make_relational_factory(self):
        executor = self

        class _MockCursor:
            def __init__(self) -> None:
                self.description = None
                self._rows: list[tuple[Any, ...]] = []
                self._offset = 0
                self.closed = False

            def execute(self, sql: str, params=None):
                low = str(sql or '').strip().lower()
                # Ignore session read-only / timeout initialization statements
                if low.startswith(('set transaction', 'set session', 'alter session', 'pragma')):
                    self.description = None
                    self._rows = []
                    self._offset = 0
                    return
                cols, rows = executor.execute_sql(sql)
                self.description = [(c, None, None, None, None, None, None) for c in cols]
                self._rows = list(rows)
                self._offset = 0

            def fetchmany(self, size: int = 100):
                batch = self._rows[self._offset:self._offset + int(size or 100)]
                self._offset += len(batch)
                return batch

            def fetchall(self):
                batch = self._rows[self._offset:]
                self._offset = len(self._rows)
                return batch

            def close(self) -> None:
                self.closed = True

        class _MockConnection:
            def __init__(self) -> None:
                self.closed = False
                self.autocommit = False

            def cursor(self) -> _MockCursor:
                return _MockCursor()

            def rollback(self) -> None:
                pass

            def cancel(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        def _factory(*_args, **_kwargs):
            return _MockConnection()

        return _factory


_KNOWN_EXPECT_KEYS = frozenset({
    'status',
    'status_in',
    'error',
    'error_contains',
    'tool_sequence',
    'tool_sequence_contains',
    'max_tool_calls',
    'final_text_contains',
    'final_text_not_contains',
    'system_prompt_invariant',
    'no_evidence_closure_invalid',
    'native_tools_not_poisoned',
    'workspace_files',
    'workspace_files_exact',
    'workspace_unchanged_after_rollback',
    'exact_call_args',
})


@dataclass(frozen=True)
class ReplayVerdict:
    """Outcome and assertion report produced by :func:`replay_cassette`."""

    ok: bool
    name: str
    host_kind: str
    status: str
    error: str
    turns: int
    tool_sequence: tuple[str, ...]
    final_text: str
    system_prompt_hashes: tuple[str, ...]
    assertions_passed: tuple[str, ...] = ()
    assertion_failures: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


def _evaluate_expectations(
    expect: Mapping[str, Any],
    *,
    status: str,
    error: str,
    turns: int,
    tool_sequence: Sequence[str],
    final_text: str,
    prompt_hashes: Sequence[str],
    events: Sequence[Any],
    workspace_snapshot_before: Mapping[str, bytes] | None = None,
    workspace_snapshot_after: Mapping[str, bytes] | None = None,
    workspace_files_reader=None,
    transport_requests: Sequence[Mapping[str, Any]] = (),
    tool_call_args: Sequence[tuple[str, Mapping[str, Any]]] = (),
    rollback_report: Any = None,
) -> tuple[list[str], list[str]]:
    passed: list[str] = []
    failed: list[str] = []

    def check(label: str, cond: bool, detail: str = '') -> None:
        if cond:
            passed.append(label)
        else:
            failed.append(f'{label}: {detail}' if detail else label)

    if not expect:
        check('expect_non_empty', False, 'cassette expect must declare explicit assertions (empty expect is rejected)')
        return passed, failed

    unknown_keys = sorted(set(expect) - _KNOWN_EXPECT_KEYS)
    if unknown_keys:
        check('known_expect_keys', False, f'unknown/misspelled expect key(s): {unknown_keys}')

    if 'status' not in expect and 'status_in' not in expect:
        check('terminal_status_declared', False, 'expect must assert terminal status or status_in')

    if 'status' in expect:
        check('status', status == expect['status'], f'expected {expect["status"]!r}, got {status!r}')
    if 'status_in' in expect:
        allowed_s = list(expect['status_in'])
        check('status_in', status in allowed_s, f'expected one of {allowed_s!r}, got {status!r}')
    if 'error' in expect:
        check('error', error == expect['error'], f'expected {expect["error"]!r}, got {error!r}')
    if 'error_contains' in expect:
        needle = str(expect['error_contains'])
        check('error_contains', needle in str(error or ''), f'{needle!r} not in {error!r}')
    if 'tool_sequence' in expect:
        expected_seq = list(expect['tool_sequence'])
        check('tool_sequence', list(tool_sequence) == expected_seq, f'expected {expected_seq!r}, got {list(tool_sequence)!r}')
    if 'tool_sequence_contains' in expect:
        for tname in expect['tool_sequence_contains']:
            check(f'tool_contains:{tname}', tname in tool_sequence, f'{tname!r} not in {list(tool_sequence)!r}')
    if 'max_tool_calls' in expect:
        limit = int(expect['max_tool_calls'])
        check('max_tool_calls', len(tool_sequence) <= limit, f'{len(tool_sequence)} > {limit}')
    if 'final_text_contains' in expect:
        needles = expect['final_text_contains']
        if isinstance(needles, str):
            needles = [needles]
        for needle in needles:
            check(f'final_contains:{needle}', needle in final_text, f'{needle!r} not in {final_text[:200]!r}')
    if 'final_text_not_contains' in expect:
        needles = expect['final_text_not_contains']
        if isinstance(needles, str):
            needles = [needles]
        for needle in needles:
            check(f'final_not_contains:{needle}', needle not in final_text, f'unexpected {needle!r} found')
    if expect.get('system_prompt_invariant'):
        uniq = set(prompt_hashes)
        check(
            'system_prompt_invariant',
            len(prompt_hashes) >= 1 and len(uniq) == 1,
            f'need >=1 sampled prompt with 1 unique hash; sampled={len(prompt_hashes)}, unique={len(uniq)}',
        )
    if expect.get('no_evidence_closure_invalid'):
        bad = [
            ev for ev in events
            if 'evidence_closure_invalid' in json.dumps(getattr(ev, 'payload', {}), ensure_ascii=False)
        ]
        check('no_evidence_closure_invalid', not bad, f'found {len(bad)} evidence_closure_invalid event(s)')
    if expect.get('native_tools_not_poisoned'):
        if len(transport_requests) < 2:
            check('native_tools_not_poisoned', False, f'need >=2 captured requests, got {len(transport_requests)}')
        else:
            later_has_tools = all(bool(req.get('payload', {}).get('tools')) for req in transport_requests[1:])
            check('native_tools_not_poisoned', later_has_tools, 'subsequent request lost tools after non-capability error')
    if 'workspace_files' in expect:
        if not callable(workspace_files_reader):
            check('workspace_files', False, 'workspace_files assertion requires workbench host')
        else:
            for rel, expected_sub in dict(expect['workspace_files']).items():
                actual = workspace_files_reader(rel)
                check(f'workspace_file:{rel}', expected_sub in actual, f'{expected_sub!r} not in {rel}')
    if 'workspace_files_exact' in expect:
        if not callable(workspace_files_reader):
            check('workspace_files_exact', False, 'workspace_files_exact assertion requires workbench host')
        else:
            for rel, expected_full in dict(expect['workspace_files_exact']).items():
                actual = workspace_files_reader(rel)
                check(f'workspace_file_exact:{rel}', actual == expected_full, f'exact content mismatch in {rel}')
    if expect.get('workspace_unchanged_after_rollback'):
        report_ok = bool(rollback_report is not None and getattr(rollback_report, 'ok', False))
        check('rollback_report_ok', report_ok, f'rollback_report failed or missing: {rollback_report!r}')
        check(
            'workspace_unchanged_after_rollback',
            workspace_snapshot_before is not None and workspace_snapshot_before == workspace_snapshot_after,
            'workspace bytes differ after ShadowCheckpointManager rollback',
        )
    if 'exact_call_args' in expect:
        for item in expect['exact_call_args']:
            idx = int(item.get('index', 0))
            if idx < len(tool_call_args):
                tname, targs = tool_call_args[idx]
                for key, exp_val in dict(item.get('args') or {}).items():
                    actual_val = targs.get(key)
                    check(
                        f'call_arg:{tname}.{key}',
                        type(actual_val) is type(exp_val) and actual_val == exp_val,
                        f'expected {exp_val!r} ({type(exp_val).__name__}), got {actual_val!r} ({type(actual_val).__name__})',
                    )
            else:
                check(f'call_arg_index:{idx}', False, f'only {len(tool_call_args)} tool call(s) recorded')

    return passed, failed


def replay_cassette(
    cassette: str | os.PathLike[str] | Mapping[str, Any],
    *,
    host_kind: Literal['workbench', 'data_center'] | None = None,
) -> ReplayVerdict:
    """Deterministically replay a full multi-turn Agent cassette offline with zero PyQt."""
    if isinstance(cassette, Mapping):
        spec = dict(cassette)
    else:
        with open(cassette, 'r', encoding='utf-8') as stream:
            spec = json.load(stream)

    name = str(spec.get('name') or 'unnamed-cassette')
    resolved_host = str(host_kind or spec.get('host_kind') or 'workbench').strip().lower()
    expect = dict(spec.get('expect') or {})

    if resolved_host == 'workbench':
        return _replay_workbench(name, spec, expect)
    if resolved_host == 'data_center':
        return _replay_data_center(name, spec, expect)
    raise ValueError(f'Unsupported host_kind: {resolved_host}')


def _replay_workbench(name: str, spec: Mapping[str, Any], expect: Mapping[str, Any]) -> ReplayVerdict:
    from tools.workbench.checkpoint import ShadowCheckpointManager
    from tools.workbench.runtime import run_agent_loop

    initial_files = dict(spec.get('workspace_files') or {})
    prompt = str(spec.get('prompt') or '')
    prior_messages = [dict(m) for m in (spec.get('messages') or ())]
    plan_confirm = bool(spec.get('plan_confirm', False))
    approve_actions = dict(spec.get('approvals') or {})
    default_approve = bool(spec.get('default_approve', True))
    rollback_after = bool(spec.get('rollback_after', False))
    capability = _normalize_replay_capability(spec.get('capability') or 'native_tools')

    transport: ScriptedStreamingTransport | None = None
    captured_prompt_hashes: list[str] = []
    events: list[Any] = []
    tool_sequence: list[str] = []
    tool_call_args: list[tuple[str, Mapping[str, Any]]] = []
    terminal_status = 'completed'
    terminal_error = ''

    def on_event(ev):
        nonlocal terminal_status, terminal_error
        events.append(ev)
        et = getattr(ev, 'event_type', '')
        payload = getattr(ev, 'payload', {}) or {}
        if et == AgentEventType.TOOL_CALL.value:
            tname = str(payload.get('name') or '')
            tool_sequence.append(tname)
            tool_call_args.append((tname, dict(payload.get('arguments') or {})))
        elif et == AgentEventType.FINAL.value:
            terminal_status = 'completed'
        elif et == AgentEventType.CANCELLED.value:
            terminal_status = 'cancelled'
            terminal_error = str(payload.get('code') or payload.get('reason') or '')
        elif et == AgentEventType.FAILED.value:
            terminal_status = 'failed'
            terminal_error = str(payload.get('code') or payload.get('error') or '')
        elif et == AgentEventType.BUDGET_EXHAUSTED.value:
            terminal_status = 'budget_exhausted'
            terminal_error = str(payload.get('reason') or '')

    def confirm_cb(title: str, preview: str) -> bool:
        for key, decision in approve_actions.items():
            if key in title or key in preview:
                return bool(decision)
        return default_approve

    with VirtualWorkspace(initial_files) as ws, tempfile.TemporaryDirectory(prefix='pengtools_ckpt_') as ckpt_tmp:
        before_snap = ws.snapshot()
        ckpt = (
            ShadowCheckpointManager(f'replay-{name}', workspace_dir=ws.root, checkpoint_root=ckpt_tmp)
            if rollback_after
            else None
        )

        if 'sse_responses' in spec:
            transport = ScriptedStreamingTransport(spec['sse_responses'])
            adapter: Any = StreamingModelAdapter(
                {
                    'id': f'replay-sse-{name}',
                    'provider': 'intranet',
                    'api_protocol': 'openai',
                    'base_url': 'http://127.0.0.1:18000/v1',
                    'model': str(spec.get('model') or 'qwen3-32b'),
                    'timeout_seconds': 30,
                    'ssl_verify': False,
                    'agent_capability': capability.value,
                },
                transport=transport,
            )
        else:
            cancel_on_turn = int(spec.get('cancel_on_turn') or 0)
            def _on_req(turn_no, req, tok):
                if cancel_on_turn and turn_no >= cancel_on_turn:
                    tok.cancel('user_cancelled')
            adapter = ScriptedModelAdapter(
                spec.get('turns') or (),
                capability=capability,
                on_request=_on_req if cancel_on_turn else None,
            )

        answer, _msgs, _calls = run_agent_loop(
            prompt,
            ws.root,
            {'id': 'replay-cfg', **(dict(spec.get('model_cfg') or {}))},
            prior_messages,
            [],
            plan_confirm=plan_confirm,
            confirm_cb=confirm_cb,
            model_adapter=adapter,
            event_cb=on_event,
            skill_snapshot=spec.get('skill_snapshot'),
            checkpoint=ckpt,
        )

        if transport is not None:
            for req in transport.captured_requests:
                msgs = req.get('payload', {}).get('messages') or []
                if msgs and msgs[0].get('role') == 'system':
                    captured_prompt_hashes.append(
                        hashlib.sha256(str(msgs[0].get('content') or '').encode('utf-8')).hexdigest()
                    )
        else:
            captured_prompt_hashes.extend(adapter.system_prompt_hashes)

        rollback_report = None
        if ckpt is not None and rollback_after:
            rollback_report = ckpt.rollback_run(ws.root)
        after_snap = ws.snapshot()

        if not terminal_error:
            for ev in reversed(events):
                if getattr(ev, 'event_type', '') in {AgentEventType.FAILED.value, AgentEventType.CANCELLED.value}:
                    payload = getattr(ev, 'payload', {}) or {}
                    terminal_error = str(payload.get('code') or payload.get('reason') or '')
                    if terminal_error:
                        break
        # Check tool results for declined codes if terminal_error still empty
        if terminal_status == 'cancelled' and not terminal_error:
            for ev in reversed(events):
                if getattr(ev, 'event_type', '') == AgentEventType.TOOL_RESULT.value:
                    code = str((getattr(ev, 'payload', {}) or {}).get('code') or '')
                    if code.startswith('USER_DECLINED') or code == 'USER_CANCELLED_PLAN':
                        terminal_error = code
                        break

        passed, failed = _evaluate_expectations(
            expect,
            status=terminal_status,
            error=terminal_error,
            turns=len(captured_prompt_hashes),
            tool_sequence=tool_sequence,
            final_text=answer,
            prompt_hashes=captured_prompt_hashes,
            events=events,
            workspace_snapshot_before=before_snap,
            workspace_snapshot_after=after_snap,
            workspace_files_reader=lambda rel: ws.read(rel) if ws.exists(rel) else '',
            transport_requests=transport.captured_requests if transport is not None else (),
            tool_call_args=tool_call_args,
            rollback_report=rollback_report,
        )

    return ReplayVerdict(
        ok=(len(failed) == 0 and len(passed) > 0),
        name=name,
        host_kind='workbench',
        status=terminal_status,
        error=terminal_error,
        turns=len(captured_prompt_hashes),
        tool_sequence=tuple(tool_sequence),
        final_text=answer,
        system_prompt_hashes=tuple(captured_prompt_hashes),
        assertions_passed=tuple(passed),
        assertion_failures=tuple(failed),
    )


def _replay_data_center(name: str, spec: Mapping[str, Any], expect: Mapping[str, Any]) -> ReplayVerdict:
    from tools.data_center.contracts import RunContext as DCRunContext
    from tools.data_center.host_runtime import DataCenterAgentRuntime

    provider = str(spec.get('provider') or 'oracle')
    database = str(spec.get('database') or 'PRODDB')
    schema = str(spec.get('schema') or 'PRPCAR')
    prompt = str(spec.get('prompt') or '')
    prior_messages = [dict(m) for m in (spec.get('messages') or ())]
    capability = _normalize_replay_capability(spec.get('capability') or 'native_tools')
    max_context_tokens = spec.get('max_context_tokens')

    mock_db = MockReadonlyExecutor(
        provider=provider,
        database=database,
        schema=schema,
        tables=spec.get('tables') or {},
        sql_rules=spec.get('sql_rules') or (),
    )

    transport: ScriptedStreamingTransport | None = None
    captured_prompt_hashes: list[str] = []
    events: list[Any] = []
    tool_sequence: list[str] = []
    tool_call_args: list[tuple[str, Mapping[str, Any]]] = []

    def on_event(ev):
        events.append(ev)
        if getattr(ev, 'event_type', '') == AgentEventType.TOOL_CALL.value:
            payload = getattr(ev, 'payload', {}) or {}
            tname = str(payload.get('name') or '')
            tool_sequence.append(tname)
            tool_call_args.append((tname, dict(payload.get('arguments') or {})))

    if 'sse_responses' in spec:
        transport = ScriptedStreamingTransport(spec['sse_responses'])
        model_cfg_id = f'replay-dc-sse-{name}'
        adapter: Any = StreamingModelAdapter(
            {
                'id': model_cfg_id,
                'provider': 'intranet',
                'api_protocol': 'openai',
                'base_url': 'http://127.0.0.1:18000/v1',
                'model': str(spec.get('model') or 'qwen3-32b'),
                'timeout_seconds': 30,
                'ssl_verify': False,
                'agent_capability': capability.value,
            },
            transport=transport,
        )
        adapter.model_config_id = model_cfg_id
    else:
        adapter = ScriptedModelAdapter(
            spec.get('turns') or (),
            capability=capability,
            model_config_id='replay-dc-cfg',
            max_context_tokens=int(max_context_tokens) if max_context_tokens else None,
        )
        model_cfg_id = 'replay-dc-cfg'

    ctx = DCRunContext(
        run_id=f'replay-dc-{name}',
        tab_id=f'replay-tab-{name}',
        profile_revision='rev-1',
        connection_id='conn-replay',
        database=database,
        schema_allowlist=(schema,),
        model_config_id=model_cfg_id,
        intent='query',
    )

    runtime = DataCenterAgentRuntime(
        ctx,
        provider=provider,
        model_adapter=adapter,
        metadata_host=mock_db.make_metadata_host(),
        relational_factory=mock_db.make_relational_factory(),
        on_event=on_event,
    )
    try:
        result = runtime.run(prompt, messages=prior_messages if prior_messages else None)
    finally:
        runtime.close()

    if transport is not None:
        for req in transport.captured_requests:
            msgs = req.get('payload', {}).get('messages') or []
            if msgs and msgs[0].get('role') == 'system':
                captured_prompt_hashes.append(
                    hashlib.sha256(str(msgs[0].get('content') or '').encode('utf-8')).hexdigest()
                )
    else:
        captured_prompt_hashes.extend(adapter.system_prompt_hashes)

    status = getattr(result.status, 'value', str(result.status))
    error = str(result.error or '')
    final_text = str(result.final_text or '')

    passed, failed = _evaluate_expectations(
        expect,
        status=status,
        error=error,
        turns=len(captured_prompt_hashes),
        tool_sequence=tool_sequence,
        final_text=final_text,
        prompt_hashes=captured_prompt_hashes,
        events=events,
        transport_requests=transport.captured_requests if transport is not None else (),
        tool_call_args=tool_call_args,
    )

    return ReplayVerdict(
        ok=(len(failed) == 0 and len(passed) > 0),
        name=name,
        host_kind='data_center',
        status=status,
        error=error,
        turns=len(captured_prompt_hashes),
        tool_sequence=tuple(tool_sequence),
        final_text=final_text,
        system_prompt_hashes=tuple(captured_prompt_hashes),
        assertions_passed=tuple(passed),
        assertion_failures=tuple(failed),
        details={'executed_sqls': list(mock_db.executed_sqls)},
    )
