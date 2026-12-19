# -*- coding: utf-8 -*-
"""Run-local snapshots and bounded inspection for advisory cross-file checks."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass

from .symbol_index import _MAX_BYTES, _MAX_SOURCE
from .verifiers import _write_problem


def _display(path):
    return ' '.join(path.splitlines()).replace('\x60', 'ˋ').replace('\\', '/')[:180]


@dataclass
class _Change:
    review: CrossFileReview
    path: str
    before: object | None
    after: object | None
    before_hash: str | None
    after_hash: str | None
    note: str
    before_ok: bool
    after_ok: bool

    def preview(self, diff):
        return f'{self.review.label} 静态预检：{self.note}\n\n{diff}' if self.note else diff

    def attach(self, result, workspace):
        if not result.get('ok'):
            return result
        if (result.get('before_sha256'), result.get('after_sha256')) != (self.before_hash, self.after_hash):
            self.note = '写入版本与预检版本不一致，请重新核对。'
            self.before_ok = self.after_ok = False
        self.review.record(self)
        if self.note:
            result[self.review.receipt] = self.note
        return result


class CrossFileReview:
    """Keep only the initial declarations and latest confirmed version of each changed file."""

    def __init__(self, workspace, cancel_cb):
        self.workspace = workspace
        self.cancel_cb = cancel_cb
        self.changes = {}
        self.partial = False

    def prepare(self, resolved, before, after, *, append=False):
        path = os.path.relpath(resolved, self.workspace)
        if append and before:
            after = before + after
        values = []
        for raw in (before, after):
            try:
                values.append((self.parse(path, raw), True))
            except Exception:
                values.append((None, False))
        (old, before_ok), (new, after_ok) = values
        note = ''
        if not after_ok:
            note = '写入内容无法完整解析或超过 256 KiB，请手动核对。'
        elif not before_ok:
            note = '修改前的文件无法完整解析，无法比较原始声明。'
        elif getattr(old, 'routes', ()) != getattr(new, 'routes', ()):
            note = '接口映射或请求已变化，请核对前后端路径、请求方式、必需查询参数和请求/响应字段。'
        elif self.contract(old) != self.contract(new):
            note = self.hint
        return _Change(self, path, old, new,
                       hashlib.sha256(before).hexdigest() if before is not None else None,
                       hashlib.sha256(after).hexdigest() if after is not None else None, note, before_ok, after_ok)

    def record(self, change):
        key = os.path.normcase(change.path)
        previous = self.changes.get(key)
        if previous:
            change.before_ok = previous.before_ok and previous.after_hash == change.before_hash
            change.before = previous.before
            change.before_hash = previous.before_hash
        self.changes[key] = change

    def notes(self, index=None):
        try:
            warnings = self._check(index)
        except Exception:
            # An optional review must never change the outcome of an approved write.
            warnings = ['静态核对未完成，请手动检查相关接口与映射。']
        if not warnings:
            return ''
        extra = f'\n另有 {len(warnings) - 5} 项待核对。' if len(warnings) > 5 else ''
        return f'\n\n{self.label} 跨文件复核（{self.scope}）：\n' + '\n'.join(
            '- ' + message for message in warnings[:5]
        ) + extra

    def _check(self, index):
        before, after = {}, {}
        warnings = []
        self.partial = False
        for change in self.changes.values():
            data = dict(path=change.path, tool='delete_file' if change.after_hash is None else 'write_file',
                        after_sha256=change.after_hash)
            if _write_problem(self.workspace, data):
                warnings.append(f'{_display(change.path)} 文件状态已变化，请重新核对。')
                continue
            if not change.after_ok or not change.before_ok:
                warnings.append(f'{_display(change.path)} {change.note if not change.after_ok else "无法核对原始版本，请手动检查。"}')
                continue
            before[change.path], after[change.path] = change.before, change.after
        warnings.extend(self.compare(before, after, index))
        if self.partial:
            warnings.append('部分文件未解析或超出索引范围，关联检查不完整。')
        return warnings

    def sources(self, candidates, max_files, *, index=None, related=None):
        """Read sandbox-approved candidates only. Cached names can exclude, never prove a link."""
        size = 0
        for count, (rel, path) in enumerate(candidates):
            if count >= max_files:
                self.partial = True
                break
            if os.path.normcase(rel) in self.changes:
                continue
            try:
                info = os.stat(path)
                length = info.st_size
                if length > _MAX_SOURCE or not stat.S_ISREG(info.st_mode):
                    self.partial = True
                    continue
                if index is not None and related:
                    symbols = index.cached_symbols(path, os.path.splitext(rel)[1].lower(), info)
                    if symbols is not None and related.isdisjoint(symbols):
                        continue
                size += length
                if size > _MAX_BYTES:
                    self.partial = True
                    break
                with open(path, 'rb') as stream:
                    raw = stream.read(length + 1)
                    modified = os.fstat(stream.fileno()).st_mtime_ns
                if len(raw) != length or info.st_mtime_ns != modified:
                    self.partial = True
                    continue
            except OSError:
                self.partial = True
                continue
            yield rel, raw
