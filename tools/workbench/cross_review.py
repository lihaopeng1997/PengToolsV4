# -*- coding: utf-8 -*-
"""Run-local snapshots and bounded inspection for advisory cross-file checks."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from dataclasses import dataclass, replace

from .symbol_index import SymbolIndex, _MAX_BYTES, _MAX_SOURCE
from .verifiers import _write_problem


def _display(path):
    return ' '.join(path.splitlines()).replace('\x60', 'ˋ').replace('\\', '/')[:180]


class PreviewEvidence:
    """Run-local approval evidence. Never keep peer source text or copy preview permissions."""

    def __init__(self):
        self.deadline = time.monotonic() + 2
        self.files = {}
        self.configs = {}
        self.complete = True

    def observe(self, path, info, raw=None):
        version = SymbolIndex._version(os.path.splitext(path)[1], info)
        digest = hashlib.sha256(raw).digest() if raw is not None else None
        previous = self.files.get(path)
        if previous:
            if previous[0] != version or (digest and previous[1] and previous[1] != digest):
                self.complete = False
            digest = digest or previous[1]
        self.files[path] = version, digest

    def matches(self, workspace, cancel_cb, changes, extensions):
        """Re-enumerate allowed peers, including new/removed files. Recheck every byte we inspected."""
        from .tools_fs import _search_files

        if not self.complete or not self.files:
            return False
        if self.configs:
            from .module_paths import configs_unchanged
            if not configs_unchanged(workspace, self.configs):
                return False
        for change in changes.values():
            if not change.before_ok or not change.after_ok or change.disk_problem(workspace):
                return False
        seen = 0
        for rel, path in _search_files(workspace, '', cancel_cb, extensions=extensions):
            if os.path.normcase(rel) in changes:
                continue
            if rel not in self.files:
                return False
            version, digest = self.files[rel]
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode) or version != SymbolIndex._version(os.path.splitext(rel)[1], info):
                return False
            if digest:
                with open(path, 'rb') as stream:
                    if hashlib.sha256(stream.read(info.st_size + 1)).digest() != digest:
                        return False
            seen += 1
        return seen == len(self.files)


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
    planned: bool = False
    impact: ReviewSummary | None = None

    def disk_problem(self, workspace):
        return _write_problem(workspace, dict(
            path=self.path, tool='delete_file' if self.after_hash is None else 'write_file',
            after_sha256=self.after_hash,
        ))

    def preview(self, diff):
        if not self.note:
            return diff
        heading = f'{self.review.label} 静态预检：{self.note}'
        if self.review.preview_cb and self.before_ok and self.after_ok and self.before_hash != self.after_hash:
            try:
                self.impact = self.review.preview_cb(self)
                heading += self.impact.preview()
            except Exception:
                heading += '\n关联预览未完成，写入后将重新核对。'
        return heading + '\n\n' + diff

    def attach(self, result, workspace):
        if not result.get('ok'):
            return result
        if (result.get('before_sha256'), result.get('after_sha256')) != (self.before_hash, self.after_hash):
            self.note = '写入版本与预检版本不一致，请重新核对。'
            self.before_ok = self.after_ok = False
        self.review.record(self)
        if self.review.issued_cb:
            self.review.issued_cb(self.impact if self.before_ok and self.after_ok else None)
        self.impact = None
        if self.note:
            result[self.review.receipt] = self.note
        return result


class CrossFileReview:
    """Keep only the initial declarations and latest confirmed version of each changed file."""

    def __init__(self, workspace, cancel_cb, *, preview_cb=None, issued_cb=None):
        self.workspace = workspace
        self.cancel_cb = cancel_cb
        self.changes = {}
        self.partial = False
        self.preview_cb = preview_cb
        self.issued_cb = issued_cb
        self.evidence = None
        self.finding_count = 0
        self.sample = ()

    def proposed(self, change, evidence):
        # A rejected proposal must not advance the real run's before/after snapshots.
        review = type(self)(self.workspace, self.cancel_cb)
        review.changes = self.changes.copy()
        review.evidence = evidence
        if change.review is self:
            review.record(replace(change, review=review, planned=True))
        return review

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
        self.finding_count = 0
        self.sample = ()
        try:
            warnings = self._check(index)
        except Exception:
            # An optional review must never change the outcome of an approved write.
            self.partial = True
            warnings = ['静态核对未完成，请手动检查相关接口与映射。']
        if self.evidence and (self.partial or len(warnings) != self.finding_count):
            self.evidence.complete = False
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
            if not change.planned and change.disk_problem(self.workspace):
                warnings.append(f'{_display(change.path)} 文件状态已变化，请重新核对。')
                continue
            if not change.after_ok or not change.before_ok:
                warnings.append(f'{_display(change.path)} {change.note if not change.after_ok else "无法核对原始版本，请手动检查。"}')
                continue
            before[change.path], after[change.path] = change.before, change.after
        # Parsing failures, external edits and scan limits are not missing business changes.
        start = len(warnings)
        warnings.extend(self.compare(before, after, index))
        self.finding_count = len(warnings) - start
        if self.evidence:
            self.sample = warnings[start:start + 4]
        if self.partial:
            warnings.append('部分文件未解析或超出索引范围，关联检查不完整。')
        return warnings

    def sources(self, candidates, max_files, *, index=None, related=None, deferred=None):
        """Read sandbox-approved candidates only. Cached names can exclude, never prove a link."""
        size = 0
        for count, (rel, path) in enumerate(candidates):
            if self.evidence and time.monotonic() > self.evidence.deadline:
                raise TimeoutError('impact preview')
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
                        if self.evidence:
                            self.evidence.observe(rel, info)
                        if deferred is not None:
                            deferred[rel] = symbols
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
            if self.evidence:
                self.evidence.observe(rel, info, raw)
            yield rel, raw


class ReviewSummary:
    """Aggregate the same static checks for a proposed change and the confirmed run."""

    def __init__(self, reviews, index, change=None):
        self.evidence = PreviewEvidence() if change else None
        if change:
            reviews = [review.proposed(change, self.evidence) for review in reviews]
        self.api = None
        self.notes = ''.join(review.notes(index) for review in reviews)
        if (any(getattr(review, 'api_models', None) for review in reviews)
                or any(getattr(c.before, key, ()) != getattr(c.after, key, ())
                       for review in reviews for c in review.changes.values() for key in ('routes', 'calls'))):
            from .api_review import ApiReview
            owner = reviews[0]
            self.api = ApiReview(owner.workspace, owner.cancel_cb, reviews)
            self.api.evidence = self.evidence
            self.notes += self.api.notes(index)
            reviews = [*reviews, self.api]
        self.count = sum(review.finding_count for review in reviews)
        # Show a sample from each affected layer even when one layer has many findings.
        self.sample = [review.sample[i] for i in range(4) for review in reviews if len(review.sample) > i][:4]

    def preview(self):
        rows = []
        if self.count:
            rows.append(f'预计写入后，本轮有 {self.count} 项关联待核对')
            rows.extend('- ' + (note[:359] + '…' if len(note) > 360 else note) for note in self.sample)
            if self.count > len(self.sample):
                rows.append(f'另有 {self.count - len(self.sample)} 项，写入后复核。')
        if not self.evidence.complete:
            rows.append('关联预览范围有限，写入后将重新核对。')
        return '\n' + '\n'.join(rows) if rows else ''
