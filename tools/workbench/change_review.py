"""Bounded, advisory Python checks for the Workbench's confirmed text edits."""

from __future__ import annotations

import ast
import builtins
import hashlib
import os
import symtable
from dataclasses import dataclass

from .sandbox import (
    _WORKSPACE_FILE_CHANGES, _is_sensitive_credential_file, _normalize_workspace_relative_path, validate_path,
)

_MAX_REVIEW_BYTES = 256 * 1024
_IMPLICIT_NAMES = frozenset(vars(builtins)) | {
    '__file__', '__cached__', '__path__', '__annotations__', '__builtins__',
}


def _unbound_globals(source: bytes) -> set[str]:
    # Compile the exact bytes, including the encoding cookie and BOM. An AST
    # alone misses errors such as a return outside a function. Never execute.
    compile(source, '<workbench>', 'exec', dont_inherit=True)
    module = symtable.symtable(source, '<workbench>', 'exec')
    bound = {s.get_name() for s in module.get_symbols() if s.is_local() or s.is_assigned()}
    refs = set()
    pending = [module]
    while pending:
        scope = pending.pop()
        pending.extend(scope.get_children())
        for symbol in scope.get_symbols():
            if symbol.is_global() and symbol.is_referenced():
                refs.add(symbol.get_name())
    return refs - bound - _IMPLICIT_NAMES


def _inspect(before: bytes | None, after: bytes) -> tuple[str, str]:
    if len(after) > _MAX_REVIEW_BYTES:
        return 'skipped', '超过 256 KiB，跳过静态检查。'
    baseline = None
    baseline_invalid = False
    if before is None:
        baseline = set()
    elif len(before) <= _MAX_REVIEW_BYTES:
        try:
            baseline = _unbound_globals(before)
        except SyntaxError:
            baseline_invalid = True
    try:
        missing = _unbound_globals(after)
    except SyntaxError as exc:
        line = f'第 {exc.lineno} 行' if exc.lineno else ''
        prefix = '新增编译错误' if baseline is not None else '编译错误'
        if baseline_invalid:
            prefix = '修改后仍无法编译'
        return 'compile_error', f'{prefix}：{line}（{type(exc).__name__}）。'

    if missing:
        tree = ast.parse(after, filename='<workbench>')
        if any(isinstance(n, ast.alias) and n.name == '*' for n in ast.walk(tree)):
            return 'compile_only', '可编译；存在星号导入，跳过名称判断。'
        introduced = missing - (baseline or set())
        if not introduced:
            return 'existing_unbound', '仍有可能未定义的全局引用，本次编辑未新增。'
        first = min((n.lineno for n in ast.walk(tree) if isinstance(n, ast.Name)
                     and isinstance(n.ctx, ast.Load) and n.id in introduced), default=None)
        location = f'第 {first} 行附近' if first else ''
        label = '新增' if baseline is not None else '存在'
        return 'possible_name_error', f'{location}{label}可能未定义的全局引用，请核对导入或定义。'
    if baseline is None:
        return 'compile_only', '修改后可编译，原文件无法比较名称引用。'
    return 'checked', '可编译，未发现新增未绑定的全局引用（未执行）。'


@dataclass(frozen=True, slots=True)
class _Review:
    status: str = ''
    note: str = ''
    digest: str = ''

    def preview(self, diff: str) -> str:
        return f'Python 静态预检：{self.note}\n\n{diff}' if self.status else diff

    def attach(self, result: dict, workspace: str) -> dict:
        """Bind the preview to the committed bytes without changing the mutation verdict."""
        if not self.status or not result.get('ok'):
            return result
        status, note = self.status, self.note
        if self.digest:
            try:
                path = result['path']
                ok, resolved, _ = validate_path(path, workspace)
                matches = False
                if ok and not _is_sensitive_credential_file(path, resolved) and os.path.isfile(resolved):
                    with open(resolved, 'rb') as stream:
                        actual = hashlib.sha256(stream.read(_MAX_REVIEW_BYTES + 1)).hexdigest()
                    matches = actual == result.get('after_sha256') == self.digest
            except Exception:
                matches = False
            if not matches:
                status, note = 'unverified', '无法核对写入内容与预检版本，请重新读取。'
        result['python_review'] = {'status': status, 'note': note}
        return result


def review_change(path: str, before: bytes | None, after: bytes, *, append: bool = False) -> _Review:
    if not path.lower().endswith('.py'):
        return _Review()
    try:
        if append and before:
            after = before + after
        status, note = _inspect(before, after)
        digest = hashlib.sha256(after).hexdigest() if status != 'skipped' else ''
        return _Review(status, note, digest)
    except Exception:
        # Advisory only: resource limits or unsupported compiler input must not
        # bypass confirmation, prevent normal edits, or expose source in errors.
        return _Review('skipped', '静态检查未完成，请手动核对。')


def append_review_notes(text: str, results, workspace: str) -> str:
    """Only the last committed version counts, including appends and deletes."""
    latest = {}
    for result in results:
        data = result.data if isinstance(result.data, dict) else {}
        if data.get('tool') not in _WORKSPACE_FILE_CHANGES or not result.ok or not result.limits.get('file_change_committed'):
            continue
        path = data.get('path')
        if not isinstance(path, str) or not path:
            continue
        key = os.path.normcase(os.path.normpath(_normalize_workspace_relative_path(path, workspace)))
        previous = latest.pop(key, None)
        review = data.get('python_review')
        if not isinstance(review, dict):
            continue
        status = review.get('status')
        # Preserve a new warning across a subsequent unrelated edit, but
        # don't surface pre-existing unknown globals as a new regression.
        if status == 'existing_unbound':
            if not previous or previous[0] != 'possible_name_error':
                continue
            status = 'possible_name_error'
        if status in {'compile_error', 'possible_name_error', 'skipped', 'unverified'}:
            display = ' '.join(path.splitlines()).replace('`', 'ˋ')[:180]
            latest[key] = status, f"- `{display}`：{review['note']}"
    notes = [note for _, note in latest.values()]
    if not notes:
        return text
    rest = f'\n另有 {len(notes) - 4} 个文件，请查阅工具回执。' if len(notes) > 4 else ''
    return text + '\n\nPython 静态复核（仅检查写入版本，不运行代码）：\n' + '\n'.join(notes[:4]) + rest


def actionable_review_issues(results, workspace: str) -> list[tuple[str, str]]:
    """Return high-confidence Python regressions (compile/name errors) from the latest committed versions."""
    latest: dict[str, tuple[str, str, str]] = {}
    for result in results:
        data = result.data if isinstance(result.data, dict) else {}
        if data.get('tool') not in _WORKSPACE_FILE_CHANGES or not result.ok or not result.limits.get('file_change_committed'):
            continue
        path = data.get('path')
        if not isinstance(path, str) or not path:
            continue
        rel = _normalize_workspace_relative_path(path, workspace).replace('\\', '/')
        key = os.path.normcase(os.path.normpath(rel))
        previous = latest.pop(key, None)
        review = data.get('python_review')
        if not isinstance(review, dict):
            continue
        status = review.get('status')
        if status == 'existing_unbound':
            if not previous or previous[0] != 'possible_name_error':
                continue
            status = 'possible_name_error'
        if status in {'compile_error', 'possible_name_error'}:
            display = ' '.join(path.splitlines()).replace('`', 'ˋ')[:180]
            latest[key] = (status, rel, f"`{display}`：{review['note']}")
    return [(rel, note) for _, rel, note in latest.values()]
