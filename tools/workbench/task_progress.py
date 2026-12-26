# -*- coding: utf-8 -*-
"""Workbench checklist receipts. A continuation can recheck scoped writes, never approvals."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass

from .checkpoint import MAX_CHECKPOINT_TOTAL_RUNS, ShadowCheckpointManager
from .sandbox import MAX_TOOL_CALLS, _WORKSPACE_FILE_CHANGES, _normalize_workspace_relative_path, validate_path
from .verifiers import _CONTINUE, _DONE, _NON_ACTION, _named_files, _write_problem


_ROW = re.compile(r'^(?:[（(]?(\d{1,6})[.、)）．]|[-*+]\s+)\s*(?:\[ \]\s*)?(.+)$')
_IGNORE = re.compile(r'示例|样例|假设|仅供参考|只读|不要执行|不执行|只(?:需|要)?(?:审查|审核|评估|列出)|'
                     r'\b(?:example|sample|review only|read.only|do not execute)\b', re.I)
_DISCUSS = re.compile(r'分析|评估|评审|审核|审查|解释|翻译|总结|校对|是否|[?？]|'
                      r'\b(?:review|evaluate|translate|summarize|discuss|analyze|assess)\b', re.I)
_ACTION_HEADING = re.compile(
    r'(?:请(?:帮我)?\s*)?(?:先\s*)?分析\s*(?:并且?|(?:[，,]\s*)?再)\s*(?:完成|执行)\s*'
    r'(?:下列|以下|下面(?:的)?)\s*(?:任务|事项|操作)\s*[:：]?'
)
_ACTIONS = {
    '读取': r'读取|阅读|\bread\b',
    '新建': r'新建|创建|\bcreate\b',
    '删除': r'删除|移除|\bdelete\b',
    '写入': r'修改|更新|修复|写入|保存|生成|重构|优化|\b(?:edit|update|fix|write|modify|refactor)\b',
    '测试': r'(?:运行|执行|跑|做|通过)(?:一下|下|全部|所有|单元|\s)*(?:测试|用例|pytest|test_)|'
            r'复测|回归测试|\bpytest\b|\brun\s+(?:the\s+)?(?:all\s+)?(?:pytest|tests?)\b',
}
_ACTION = re.compile('|'.join(f'(?P<{name}>{pattern})' for name, pattern in _ACTIONS.items()), re.I)
_JOIN = re.compile(r'(?:[，,；;、]|并且|并|然后|同时|以及|和|再|\band\b|\bthen\b)\s*'
                   r'(?=(?:说明|解释|分析|总结|给出|列出|检查|验证|\bexplain\b|' + '|'.join(_ACTIONS.values()) + r'))', re.I)
_ALL_DONE = re.compile(
    r'(?:全部|所有|都|均|每一项|全都).{0,16}(?:完成|搞定|处理好|落实)|'
    r'(?:完成|搞定|落实).{0,10}(?:全部|所有)|\ball\b.{0,30}\b(?:done|completed|finished)\b', re.I,
)
_MANUAL = ('核对', '')
_DETAIL_LIMIT = 24
_ANSWER_ROW = re.compile(r'^(?:#+\s*|[（(])?(\d{1,6})[.、)）．:：\s]\s*(\S.*)$')


@dataclass(frozen=True)
class _Item:
    number: int
    operations: tuple[tuple[str, str], ...]


def _operations(text: str) -> tuple[tuple[str, str], ...]:
    """One list row can require several independent receipts. Ambiguity never grants permission."""
    if (len(text) > 512 or _NON_ACTION.search(text) or _IGNORE.search(text)
            or re.search(r'如果|是否|[?？]|\bif\b', text, re.I)):
        return (_MANUAL,)
    operations = []
    for part in _JOIN.split(text):
        match = _ACTION.match(part)
        if not match or '::' in part:
            operations.append(_MANUAL)
            continue
        action = match.lastgroup
        targets = re.sub(r'(?<=[a-zA-Z0-9])(?:和|与|以及|及)(?=\S+\.)', ' ', part[match.end():])
        files = _named_files(targets, command=True)
        if action == '测试' and not files:
            files = {'.' if re.search(r'全部|所有|全量|\ball\b', part, re.I) else ''}
        if not files:
            operations.append(_MANUAL)
        operations.extend((action, path) for path in sorted(files))
    return tuple(dict.fromkeys(operations))


def _items(prompt: str) -> tuple[tuple[_Item, ...], int]:
    """Keep the original denominator even for unknown, duplicate or over-budget rows."""
    rows = []
    fence = ''
    ordinal = 0
    plain = []
    seen = set()
    has_command = False
    action_heading = False
    for raw in prompt.splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence):
                fence = ''
            continue
        if line.startswith(('~~~', '\x60\x60\x60')):
            fence = line[:3]
            continue
        if not line or line.startswith('>'):
            continue
        if line.startswith(('<workspace_reference_context>', '<project_reference_context>',
                            '以下是绑定工作区', '以下是本次附带', 'The following are', 'Attached workspace images')):
            break
        match = _ROW.match(line)
        if not match:
            if re.fullmatch(r'(?:请)?(?:不要|不用|无需|暂不)(?:提交|推送|打包)(?:代码)?[。！!]*', line):
                continue
            # Only exempt a standalone action heading followed by explicit rows.
            # Additional prose can narrow the request back to discussion or read-only work.
            if action_heading or _IGNORE.search(line) or _NON_ACTION.search(line):
                return (), 0
            if _DISCUSS.search(line):
                if ordinal or plain or not _ACTION_HEADING.fullmatch(line):
                    return (), 0
                action_heading = True
                continue
            plain.append(line)
            continue
        ordinal += 1
        if ordinal > MAX_TOOL_CALLS:
            continue
        text = re.sub(r'^(?:请(?:帮我)?|再|然后|please\s+)\s*', '', match[2], flags=re.I)
        has_command |= bool(_ACTION.match(text))
        operations = _operations(text)
        # The same write receipt cannot establish two independent requirements.
        distinct = dict.fromkeys(_MANUAL if op in seen else op for op in operations)
        rows.append(_Item(int(match[1] or ordinal), tuple(distinct)))
        seen.update(operations)
    if not rows and len(plain) == 1:
        # Only promote unambiguous parallel commands. Leave discussion and ordinary prose alone.
        line = re.sub(r'^(?:请(?:帮我)?|please\s+)\s*', '', plain[0], flags=re.I)
        parts = re.split(r'[，,；;]\s*', line)
        if len(parts) > 1 and _ACTION.match(parts[0]):
            actions = [match.lastgroup for part in parts if (match := _ACTION.match(part)) and _named_files(part)]
            if len(actions) >= 2 and len(set(actions)) == 1:
                return _items('\n'.join('- ' + part for part in parts))
        if len(parts) == 1 and _ACTION.match(line):
            paths = {path for _, path in _operations(line) if path not in ('', '.')}
            if len(paths) > 1:
                return _items('- ' + line)
    if not has_command or (ordinal == 1 and len(seen) == 1):
        return (), 0
    if len({row.number for row in rows}) != len(rows):
        rows = [_Item(i, row.operations) for i, row in enumerate(rows, 1)]
    return tuple(rows), ordinal


def resume_key(workspace, origin, prompt, run_id):
    """Invalidate a continuation after edits, workspace changes, or a move to a different thread."""
    scope = [os.path.normcase(os.path.realpath(workspace)), origin, prompt, run_id]
    return hashlib.sha256(json.dumps(scope, ensure_ascii=True).encode('ascii')).hexdigest()


class TaskProgress:
    """Read/test evidence is always run-local. Writes are checked again before delivery."""

    def __init__(self, prompt: str):
        self.items, self.total = _items(prompt)
        self.manual = {row.number for row in self.items if _MANUAL in row.operations}
        self.test_targets = {target for row in self.items for action, target in row.operations if action == '测试'}
        self.reads = set()
        self.read_offsets = {}
        self.failed_reads = set()
        self.failed_writes = set()
        self.original = {}
        self.writes = {}
        self.tests = {}
        self.stale = set()
        self.resumed = False
        self.prior_writes = {}
        self.recheck = set()

    @classmethod
    def for_turn(cls, prompt, messages, checkpoint):
        origin = getattr(checkpoint, 'workbench_origin', None)
        if (not _CONTINUE.fullmatch(prompt.strip()) or not origin or len(origin) != 3
                or not messages or messages[-1].get('id') != origin[2] or messages[-1]['role'] != 'user'):
            return cls(prompt)

        # Walk only adjacent, explicitly continued turns, never matching a free-form assistant message.
        workspace = checkpoint.workspace_dir
        runs = []
        cursor = len(messages) - 2
        while cursor > 0:
            answer = messages[cursor]
            if answer['role'] != 'assistant' or not answer.get('checklist_resume'):
                break
            while cursor >= 0 and messages[cursor]['role'] != 'user':
                cursor -= 1
            if cursor < 0:
                break
            user = messages[cursor]
            previous = user.get('display_content', user['content'])
            binding = (*origin[:2], user['id'])
            rid = answer.get('checkpoint_run_id', '')
            if answer['checklist_resume'] != resume_key(workspace, binding, previous, rid):
                break
            if rid and len(runs) < MAX_CHECKPOINT_TOTAL_RUNS:
                runs.append((rid, binding))
            if not _CONTINUE.fullmatch(previous.strip()):
                tasks = cls(previous)
                if tasks.items:
                    tasks.resumed = True
                    tasks._restore_writes(workspace, checkpoint.root_dir, runs)
                return tasks
            cursor -= 1
        return cls(prompt)

    def _restore_writes(self, workspace, root, runs):
        targets = {path for row in self.items for action, path in row.operations
                   if action in ('写入', '新建', '删除')}
        for rid, binding in reversed(runs):
            cp = ShadowCheckpointManager.open_existing(rid, workspace, checkpoint_root=root)
            changes = cp.committed_changes(workspace, binding) if cp and cp.workbench_origin == binding else ()
            if not changes:
                # Never credit an earlier version across a missing or rolled-back checkpoint.
                self.original.clear()
                self.writes.clear()
                self.recheck.update(targets)
                continue
            for path, before, after in changes:
                key = os.path.normcase(os.path.normpath(path))
                if key not in targets:
                    continue
                self.original.setdefault(key, before)
                self.writes[key] = dict(path=path, tool='delete_file' if after is None else 'write_file',
                                        before_sha256=self.original[key], after_sha256=after)
        self.summary(workspace)
        self.prior_writes = dict(self.writes)
        self.recheck.update(self.writes)

    def needs_reread(self, path, workspace) -> bool:
        key = os.path.normcase(os.path.normpath(_normalize_workspace_relative_path(path, workspace)))
        if key not in self.recheck or key in self.reads:
            return False
        ok, resolved, _ = validate_path(key, workspace)
        return ok and os.path.isfile(resolved)

    def record(self, call, result, *, unresolved_tests: bool):
        data = result.data if isinstance(result.data, dict) else {}
        if call.name == 'run_test':
            try:
                args = shlex.split(str(call.arguments.get('args') or ''), posix=False)
            except ValueError:
                return
            paths = [arg.strip('"\'') for arg in args if not arg.startswith('-')]
            targets = {os.path.normcase(os.path.normpath(path)) for path in paths} or {'.'}
            passed = result.ok and type(data.get('returncode')) is int and data['returncode'] == 0
            for target in self.test_targets:
                if not target or target in targets:
                    if passed and not target and unresolved_tests:
                        self.tests[target] = '仍有失败'
                    else:
                        self.tests[target] = '已通过' if passed else '未通过'
            return
        path = data.get('path') if result.ok else call.arguments.get('path')
        if not isinstance(path, str) or not path:
            return
        key = os.path.normcase(os.path.normpath(path))
        if not result.ok:
            if call.name == 'read_file':
                self.failed_reads.add(key)
            elif call.name in _WORKSPACE_FILE_CHANGES:
                self.failed_writes.add(key)
            return
        if call.name == 'read_file':
            self.failed_reads.discard(key)
            # A complete sequence must start at the beginning, without gaps or mixing file versions.
            by_line = 'start_line' in data
            unit, first = ('line', 1) if by_line else ('offset', 0)
            start = data.get('start_' + unit, first)
            digest = data.get('sha256')
            cursor = (key, unit, digest)
            if data.get('offloaded') or data.get('document_truncated') or start > self.read_offsets.get(cursor, first):
                return
            if not data.get('truncated'):
                self.reads.add(key)
            elif digest and type(data.get('next_' + unit)) is int:
                self.read_offsets[cursor] = max(self.read_offsets.get(cursor, first), data['next_' + unit])
        elif call.name in _WORKSPACE_FILE_CHANGES and result.limits.get('file_change_committed'):
            self.failed_writes.discard(key)
            self.recheck.discard(key)
            self.original.setdefault(key, data.get('before_sha256'))
            self.writes[key] = data
            self.stale.discard(key)
            self.tests = {row: '待复测' for row in self.tests}

    def _state(self, action, target, workspace):
        if action == '核对':
            return '待人工核对'
        if action == '测试':
            return self.tests.get(target, '待测试')
        if action == '读取':
            if target not in self.reads and target in self.failed_reads:
                return '读取失败'
            return '已读取' if target in self.reads else '待读取'
        data = self.writes.get(target)
        if not data or (action == '删除') != (data.get('tool') == 'delete_file'):
            if target in self.failed_writes:
                return action + '失败'
            return '待' + action
        before = self.original[target]
        if action == '新建' and before:
            return '未新建'
        if data.get('after_sha256') == before:
            return '无净变更'
        if workspace is not None and _write_problem(workspace, data):
            self.stale.add(target)
        if target in self.stale:
            return '文件状态待核对'
        return '已' + action

    def summary(self, workspace=None):
        # Host-generated labels only; do not promote paths, prose or tool output to system instructions.
        states = [(row.number, [self._state(*op, workspace) for op in row.operations]) for row in self.items]
        complete, pending = [], []
        for number, parts in states:
            if self.stale:
                parts = ['待复测' if state == '已通过' else state for state in parts]
            missing = [state for state in parts if not state.startswith('已')]
            label = '、'.join(dict.fromkeys(missing or parts))
            if len(parts) > 1:
                label += f'（{len(parts) - len(missing)}/{len(parts)}）'
            (pending if missing else complete).append(f'#{number} {label}')
        details = pending + complete
        if len(details) > _DETAIL_LIMIT:
            details = details[:_DETAIL_LIMIT] + [f'另有 {len(details) - _DETAIL_LIMIT} 项未展开']
        if self.total > len(self.items):
            details.append(f'另有 {self.total - len(self.items)} 项超出单轮核验上限，请拆分任务')
        return len(complete), '、'.join(details)

    def manual_answer(self, answer: str, done: int) -> bool:
        """A numbered explanation may be shown for review. It is never a tool receipt."""
        if not self.manual or done + len(self.manual) != self.total:
            return False
        if _ALL_DONE.search(answer):
            return False
        if any(not self._state(action, target, None).startswith('已') or (action == '测试' and self.stale)
               for row in self.items if row.number in self.manual
               for action, target in row.operations if action != '核对'):
            return False
        answered = set()
        for line in answer.replace('**', '').splitlines():
            match = _ANSWER_ROW.match(line.strip())
            if match and not _DONE.fullmatch(match[2].strip()):
                answered.add(int(match[1]))
        return self.manual <= answered
