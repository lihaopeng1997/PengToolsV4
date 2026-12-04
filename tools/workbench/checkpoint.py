# -*- coding: utf-8 -*-
"""Shadow checkpoints (WAL-backed run-level safe rollback) and continuation grants."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

from .sandbox import (
    _create_exclusive_file,
    _file_fingerprint,
    _is_within_workspace,
    _now,
    _quarantine_and_delete_file,
    validate_path,
)


MAX_CHECKPOINT_RUN_BYTES = 32 * 1024 * 1024  # 32 MB per run
MAX_CHECKPOINT_TOTAL_RUNS = 20
MAX_CHECKPOINT_TOTAL_BYTES = 128 * 1024 * 1024  # 128 MB across retained runs

_UNSET = object()

_ROOT_LOCKS_GUARD = threading.Lock()
_ROOT_LOCKS: dict[str, threading.RLock] = {}

# Process-wide registry of active/in-progress and currently-rolling-back run directories
# keyed by canonical checkpoint root. Global pruning MUST NEVER delete protected runs.
_PROTECTED_RUNS_GUARD = threading.Lock()
_PROTECTED_RUNS: dict[str, dict[str, int]] = {}  # root_key -> {run_dir_key: ref_count}


def _root_lock(root_dir: str) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(root_dir))
    with _ROOT_LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ROOT_LOCKS[key] = lock
        return lock


def _pin_run_dir(root_dir: str, run_dir: str) -> None:
    rkey = os.path.normcase(os.path.abspath(root_dir))
    dkey = os.path.normcase(os.path.abspath(run_dir))
    with _PROTECTED_RUNS_GUARD:
        bucket = _PROTECTED_RUNS.setdefault(rkey, {})
        bucket[dkey] = bucket.get(dkey, 0) + 1


def _unpin_run_dir(root_dir: str, run_dir: str) -> None:
    rkey = os.path.normcase(os.path.abspath(root_dir))
    dkey = os.path.normcase(os.path.abspath(run_dir))
    with _PROTECTED_RUNS_GUARD:
        bucket = _PROTECTED_RUNS.get(rkey)
        if not bucket or dkey not in bucket:
            return
        remaining = bucket[dkey] - 1
        if remaining <= 0:
            bucket.pop(dkey, None)
        else:
            bucket[dkey] = remaining


def _is_run_dir_pinned(root_dir: str, run_dir: str) -> bool:
    rkey = os.path.normcase(os.path.abspath(root_dir))
    dkey = os.path.normcase(os.path.abspath(run_dir))
    with _PROTECTED_RUNS_GUARD:
        return _PROTECTED_RUNS.get(rkey, {}).get(dkey, 0) > 0


def _norm_rel_key(relative_path: str) -> str:
    return os.path.normcase(os.path.normpath(str(relative_path or '').replace('\\', '/').strip()))


class PathGrantMap:
    """Track per-run continued-write grants independently for each file path.

    Editing file B no longer wipes the user's continued-write grant for file A.
    """

    def __init__(self) -> None:
        self._grants: dict[str, tuple[str, tuple[bool, str]]] = {}

    def clear(self, relative_path: str | None = None) -> None:
        if relative_path is None:
            self._grants.clear()
        else:
            self._grants.pop(_norm_rel_key(relative_path), None)

    def has_matching_grant(self, run_id: str, relative_path: str, fingerprint: tuple[bool, str]) -> bool:
        entry = self._grants.get(_norm_rel_key(relative_path))
        return entry is not None and entry == (run_id, fingerprint)

    def confirm_or_grant(
        self,
        run_id: str,
        title: str,
        preview: str,
        relative_path: str,
        fingerprint: tuple[bool, str],
        confirm_file_cb,
    ) -> bool:
        key = _norm_rel_key(relative_path)
        existing = self._grants.get(key)
        if existing == (run_id, fingerprint):
            return True
        if existing is not None and existing[0] == run_id:
            preview = '文件在上次写入后已变化，请核对最新差异。\n\n' + preview
        self._grants.pop(key, None)
        accepted, allow_continued = confirm_file_cb(title, preview)
        if accepted and allow_continued:
            self._grants[key] = (run_id, fingerprint)
        return bool(accepted)

    def advance_after_write(self, run_id: str, relative_path: str, after_sha256: str) -> None:
        key = _norm_rel_key(relative_path)
        existing = self._grants.get(key)
        if existing is not None and existing[0] == run_id and after_sha256:
            self._grants[key] = (run_id, (True, after_sha256))


@dataclass(frozen=True, slots=True)
class CheckpointBackupReceipt:
    """Pre-commit backup verdict; a failed receipt MUST abort file mutation."""

    ok: bool
    code: str = 'OK'
    error: str = ''
    before_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class RollbackReport:
    ok: bool
    run_id: str
    restored: tuple[str, ...] = ()
    skipped_modified: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    already_restored: tuple[str, ...] = ()
    removed_created: tuple[str, ...] = ()
    skipped_created_unconfirmed: tuple[str, ...] = ()
    details: tuple[dict[str, Any], ...] = ()


def _default_checkpoints_root() -> str:
    """Resolve checkpoint root under PengToolsHub's fixed local data directory (never CWD)."""
    try:
        from config import local_data_dir
        return os.path.join(local_data_dir(), 'ai_local', 'checkpoints')
    except Exception:
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(base, 'data', 'ai_local', 'checkpoints')


def _dir_size_and_mtime(path: str) -> tuple[int, float]:
    size = 0
    mtime = 0.0
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return 0, 0.0
    for dp, _dn, fns in os.walk(path):
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                st = os.stat(fp)
                size += st.st_size
                mtime = max(mtime, st.st_mtime)
            except OSError:
                pass
    return size, mtime


class ShadowCheckpointManager:
    """WAL-backed shadow checkpoints under ``<local_data_dir>/ai_local/checkpoints/<run_id>/``.

    Invariants (P0 / R1 / R3):
    - ``prepare_before_mutation`` verifies disk backup existence + SHA-256 on entry reuse,
      checks single-run and global quotas (never evicting active or rolling-back runs,
      failing closed when capacity is exhausted), and atomically persists a WAL ``pending``
      intent (including ``planned_after_sha256``) BEFORE the target file is mutated.
    - ``record_after_mutation`` transitions the WAL entry to ``committed``.
    - ``abort_pending_mutation`` cleans up uncommitted WAL intent when a mutation is cancelled
      or rejected before disk commit.
    - ``rollback_run`` pins the run against concurrent pruning, handles both ``committed``
      and crash-interrupted ``pending`` entries safely, skips user-edited or newly occupied
      paths without clobbering, respects ``remove_created`` confirmation for created files,
      verifies restored SHA-256 against ``before_sha256``, and persists per-entry completion
      immediately so retries never rewrite already-restored files.
    """

    def __init__(
        self,
        run_id: str,
        *,
        workspace_dir: str | None = None,
        checkpoint_root: str | None = None,
        max_run_bytes: int = MAX_CHECKPOINT_RUN_BYTES,
        max_total_runs: int = MAX_CHECKPOINT_TOTAL_RUNS,
        max_total_bytes: int = MAX_CHECKPOINT_TOTAL_BYTES,
        active: bool = True,
    ) -> None:
        safe_id = ''.join(ch for ch in str(run_id or '') if ch.isalnum() or ch in ('-', '_'))[:64] or 'run'
        self.run_id = safe_id
        self.workspace_dir = (
            os.path.realpath(os.path.abspath(str(workspace_dir)))
            if workspace_dir else ''
        )
        self.root_dir = os.path.abspath(checkpoint_root or _default_checkpoints_root())
        self.run_dir = os.path.join(self.root_dir, self.run_id)
        self.manifest_path = os.path.join(self.run_dir, 'manifest.json')
        self.max_run_bytes = max(1024, int(max_run_bytes))
        self.max_total_runs = max(1, int(max_total_runs))
        self.max_total_bytes = max(self.max_run_bytes, int(max_total_bytes))
        self._lock = _root_lock(self.root_dir)
        self._entries: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._bytes_used = 0
        self._status: str = 'active' if active else 'completed'
        self._pinned = False
        self.last_error: str = ''
        self._load_existing()
        if active:
            self.mark_active()

    def mark_active(self) -> None:
        """Pin this run so global pruning from any workspace cannot delete its backups."""
        with self._lock:
            self._status = 'active'
            if not self._pinned:
                _pin_run_dir(self.root_dir, self.run_dir)
                self._pinned = True
            if os.path.isfile(self.manifest_path):
                try:
                    self._save_manifest()
                except OSError:
                    pass

    def mark_completed(self) -> None:
        """Release active-run protection once the turn finishes (still pinned during rollback)."""
        with self._lock:
            if self._status == 'active':
                self._status = 'completed'
            if self._pinned:
                _unpin_run_dir(self.root_dir, self.run_dir)
                self._pinned = False
            if os.path.isfile(self.manifest_path):
                try:
                    self._save_manifest()
                except OSError:
                    pass

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._pinned

    def _load_existing(self) -> None:
        if not os.path.isfile(self.manifest_path):
            return
        try:
            with open(self.manifest_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            if not self.workspace_dir and data.get('workspace_dir'):
                self.workspace_dir = str(data.get('workspace_dir') or '')
            if data.get('status'):
                self._status = str(data.get('status'))
            self._entries.clear()
            self._order.clear()
            self._bytes_used = 0
            for item in data.get('entries') or ():
                if not isinstance(item, dict) or not item.get('rel_path'):
                    continue
                key = _norm_rel_key(item['rel_path'])
                self._entries[key] = dict(item)
                if key not in self._order:
                    self._order.append(key)
                self._bytes_used += int(item.get('backup_bytes') or 0)
        except Exception:
            pass

    def _save_manifest(self) -> None:
        os.makedirs(self.run_dir, exist_ok=True)
        payload = {
            'version': 2,
            'run_id': self.run_id,
            'workspace_dir': self.workspace_dir,
            'status': self._status,
            'updated_at': _now(),
            'bytes_used': self._bytes_used,
            'entries': [self._entries[k] for k in self._order if k in self._entries],
        }
        fd, tmp = tempfile.mkstemp(prefix='.manifest-', suffix='.tmp', dir=self.run_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.manifest_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _verify_entry_backup_locked(self, entry: dict[str, Any]) -> tuple[bool, str, str]:
        """Verify that an existing entry's on-disk backup still exists and matches before_sha256."""
        if not entry.get('existed'):
            return True, 'OK', ''
        backup_name = str(entry.get('backup_file') or '')
        if not backup_name:
            return False, 'CHECKPOINT_BACKUP_MISSING', f'缺少原文件备份记录：{entry.get("rel_path")}'
        backup_path = os.path.join(self.run_dir, backup_name)
        if not os.path.isfile(backup_path):
            return False, 'CHECKPOINT_BACKUP_MISSING', f'原文件备份已丢失：{entry.get("rel_path")}，拒绝继续变更'
        try:
            with open(backup_path, 'rb') as f:
                raw = f.read()
        except OSError as exc:
            return False, 'CHECKPOINT_BACKUP_CORRUPTED', f'原文件备份不可读（{type(exc).__name__}），拒绝继续变更'
        expected = entry.get('before_sha256')
        actual = hashlib.sha256(raw).hexdigest()
        if expected and actual != expected:
            return False, 'CHECKPOINT_BACKUP_CORRUPTED', f'备份文件校验和损坏：{entry.get("rel_path")}，已中止操作'
        return True, 'OK', ''

    def _is_run_protected_locked(self, full_run_dir: str) -> bool:
        norm = os.path.normcase(os.path.abspath(full_run_dir))
        if norm == os.path.normcase(os.path.abspath(self.run_dir)):
            return True
        if _is_run_dir_pinned(self.root_dir, full_run_dir):
            return True
        return False

    def _ensure_global_quota_locked(self, incoming_bytes: int = 0) -> tuple[bool, str]:
        """Prune oldest *inactive* runs to fit global limits; fail-closed if protected runs fill quota."""
        os.makedirs(self.root_dir, exist_ok=True)
        current_norm = os.path.normcase(os.path.abspath(self.run_dir))
        current_exists = os.path.isdir(self.run_dir)

        runs: list[tuple[float, int, str, bool]] = []
        total_bytes = 0
        try:
            for name in os.listdir(self.root_dir):
                full = os.path.join(self.root_dir, name)
                if not os.path.isdir(full):
                    continue
                size, mtime = _dir_size_and_mtime(full)
                protected = self._is_run_protected_locked(full)
                runs.append((mtime, size, full, protected))
                total_bytes += size
        except OSError as exc:
            return False, f'无法扫描全局备份配额目录（{type(exc).__name__}）'

        projected_runs = len(runs) + (0 if current_exists else 1)
        projected_bytes = total_bytes + max(0, int(incoming_bytes))

        # Only evict unprotected (inactive/completed) runs, oldest first.
        evictable = sorted(
            (item for item in runs if not item[3] and os.path.normcase(os.path.abspath(item[2])) != current_norm),
            key=lambda item: item[0],
        )
        for _mtime, size, path, _prot in evictable:
            if projected_runs <= self.max_total_runs and projected_bytes <= self.max_total_bytes:
                break
            try:
                shutil.rmtree(path)
                projected_runs = max(0, projected_runs - 1)
                projected_bytes = max(0, projected_bytes - size)
            except OSError:
                continue

        if projected_runs > self.max_total_runs:
            return False, (
                f'全局活动影子备份轮数已达上限（{self.max_total_runs} 轮），'
                '为避免清除进行中或撤回中的任务原件，拒绝本次变更'
            )
        if projected_bytes > self.max_total_bytes:
            return False, (
                f'全局影子备份空间不足（上限 {self.max_total_bytes // 1024}KB，当前活动任务受保护不可清理），'
                '拒绝本次变更以保障所有活动任务可回滚'
            )
        return True, ''

    def prepare_before_mutation(
        self,
        rel_path: str,
        resolved_path: str,
        *,
        planned_after_sha256: Any = _UNSET,
        operation: str = 'modify',
    ) -> CheckpointBackupReceipt:
        """WAL prepare gate BEFORE mutating or deleting ``rel_path``.

        - First mutation of ``rel_path`` in this run snapshots exact raw original bytes.
        - Subsequent mutations of ``rel_path`` in the same run re-verify the original backup
          file on disk (existence + SHA-256) before approving.
        - Checks both per-run and global quotas without ever evicting active/rolling-back runs.
        - Persists WAL ``pending`` state + ``planned_after_sha256`` atomically before returning.
        """
        with self._lock:
            key = _norm_rel_key(rel_path)
            existing = self._entries.get(key)
            if existing is not None:
                ok_bak, code_bak, err_bak = self._verify_entry_backup_locked(existing)
                if not ok_bak:
                    self.last_error = err_bak
                    return CheckpointBackupReceipt(ok=False, code=code_bak, error=err_bak)
                if not os.path.isfile(self.manifest_path):
                    msg = f'影子备份清单已丢失：{rel_path}，拒绝继续变更'
                    self.last_error = msg
                    return CheckpointBackupReceipt(ok=False, code='CHECKPOINT_BACKUP_MISSING', error=msg)
                prev_snapshot = dict(existing)
                existing['state'] = 'pending'
                existing['pending_op'] = str(operation or 'modify')
                if planned_after_sha256 is not _UNSET:
                    existing['planned_after_sha256'] = planned_after_sha256
                else:
                    existing['planned_after_sha256'] = None if operation == 'delete' else ''
                existing['pending_since'] = _now()
                try:
                    self._save_manifest()
                except OSError as exc:
                    self._entries[key] = prev_snapshot
                    msg = f'撤回清单预写失败（{type(exc).__name__}），已中止变更'
                    self.last_error = msg
                    return CheckpointBackupReceipt(ok=False, code='CHECKPOINT_WRITE_FAILED', error=msg)
                self.last_error = ''
                return CheckpointBackupReceipt(ok=True, before_sha256=existing.get('before_sha256'))

            backup_path = ''
            backup_name = None
            backup_bytes = 0
            before_sha = None
            try:
                existed = os.path.isfile(resolved_path)
                raw = b''
                if existed:
                    size = os.path.getsize(resolved_path)
                    if self._bytes_used + size > self.max_run_bytes:
                        msg = (
                            f'影子备份超过单轮配额上限（{self.max_run_bytes // 1024}KB），'
                            f'拒绝继续修改或删除 {rel_path} 以免丢失撤回保护'
                        )
                        self.last_error = msg
                        return CheckpointBackupReceipt(ok=False, code='CHECKPOINT_QUOTA_EXCEEDED', error=msg)
                    with open(resolved_path, 'rb') as f:
                        raw = f.read()
                    if self._bytes_used + len(raw) > self.max_run_bytes:
                        msg = (
                            f'影子备份超过单轮配额上限（{self.max_run_bytes // 1024}KB），'
                            f'拒绝继续修改或删除 {rel_path} 以免丢失撤回保护'
                        )
                        self.last_error = msg
                        return CheckpointBackupReceipt(ok=False, code='CHECKPOINT_QUOTA_EXCEEDED', error=msg)
                    before_sha = hashlib.sha256(raw).hexdigest()
                    backup_bytes = len(raw)

                # Enforce global quota BEFORE creating this run dir or backup file
                ok_quota, quota_err = self._ensure_global_quota_locked(incoming_bytes=backup_bytes)
                if not ok_quota:
                    self.last_error = quota_err
                    return CheckpointBackupReceipt(ok=False, code='CHECKPOINT_GLOBAL_QUOTA_EXCEEDED', error=quota_err)

                if existed:
                    os.makedirs(self.run_dir, exist_ok=True)
                    backup_name = f"{len(self._order):04d}_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}.bak"
                    backup_path = os.path.join(self.run_dir, backup_name)
                    fd, tmp_bak = tempfile.mkstemp(prefix='.bak-', suffix='.tmp', dir=self.run_dir)
                    try:
                        with os.fdopen(fd, 'wb') as out:
                            out.write(raw)
                            out.flush()
                            os.fsync(out.fileno())
                        os.replace(tmp_bak, backup_path)
                    finally:
                        if os.path.exists(tmp_bak):
                            try:
                                os.unlink(tmp_bak)
                            except OSError:
                                pass

                planned_val = (
                    planned_after_sha256
                    if planned_after_sha256 is not _UNSET
                    else (None if operation == 'delete' else '')
                )
                entry = {
                    'rel_path': str(rel_path).replace('\\', '/'),
                    'existed': existed,
                    'before_sha256': before_sha,
                    'last_after_sha256': before_sha,
                    'planned_after_sha256': planned_val,
                    'pending_op': str(operation or ('create' if not existed else 'modify')),
                    'state': 'pending',
                    'committed_once': False,
                    'backup_file': backup_name,
                    'backup_bytes': backup_bytes,
                    'recorded_at': _now(),
                    'pending_since': _now(),
                    'restored': False,
                }
                self._entries[key] = entry
                self._order.append(key)
                self._bytes_used += backup_bytes
                try:
                    self._save_manifest()
                except OSError:
                    self._entries.pop(key, None)
                    if key in self._order:
                        self._order.remove(key)
                    self._bytes_used = max(0, self._bytes_used - backup_bytes)
                    if backup_path and os.path.exists(backup_path):
                        try:
                            os.unlink(backup_path)
                        except OSError:
                            pass
                    raise
                self.last_error = ''
                return CheckpointBackupReceipt(ok=True, before_sha256=before_sha)
            except OSError as exc:
                msg = f'影子备份写入失败（{type(exc).__name__}），为保护原文件已中止修改'
                self.last_error = msg
                return CheckpointBackupReceipt(ok=False, code='CHECKPOINT_WRITE_FAILED', error=msg)

    def abort_pending_mutation(self, rel_path: str) -> None:
        """Roll back an uncommitted WAL pending intent when target mutation was cancelled/aborted."""
        with self._lock:
            key = _norm_rel_key(rel_path)
            entry = self._entries.get(key)
            if entry is None or entry.get('state') != 'pending':
                return
            if not entry.get('committed_once'):
                backup_name = entry.get('backup_file')
                backup_bytes = int(entry.get('backup_bytes') or 0)
                self._entries.pop(key, None)
                if key in self._order:
                    self._order.remove(key)
                self._bytes_used = max(0, self._bytes_used - backup_bytes)
                if backup_name:
                    backup_path = os.path.join(self.run_dir, str(backup_name))
                    if os.path.exists(backup_path):
                        try:
                            os.unlink(backup_path)
                        except OSError:
                            pass
            else:
                entry['state'] = 'committed'
                entry['pending_op'] = None
                entry['planned_after_sha256'] = None
            try:
                if self._entries:
                    self._save_manifest()
                elif os.path.isfile(self.manifest_path):
                    self._save_manifest()
            except OSError:
                pass

    def record_before_mutation(self, rel_path: str, resolved_path: str) -> bool:
        """Backward-compatible boolean wrapper over :meth:`prepare_before_mutation`."""
        return self.prepare_before_mutation(rel_path, resolved_path).ok

    def record_after_mutation(self, rel_path: str, *, after_sha256: str | None) -> tuple[bool, str]:
        """Transition WAL entry to ``committed`` with the latest Agent-written SHA-256."""
        with self._lock:
            key = _norm_rel_key(rel_path)
            entry = self._entries.get(key)
            if entry is None:
                msg = f'撤回清单缺少条目：{rel_path}'
                self.last_error = msg
                return False, msg
            previous = dict(entry)
            entry['last_after_sha256'] = after_sha256
            entry['state'] = 'committed'
            entry['committed_once'] = True
            entry['pending_op'] = None
            entry['planned_after_sha256'] = None
            entry['restored'] = False
            try:
                self._save_manifest()
                return True, ''
            except OSError as exc:
                self._entries[key] = previous
                msg = f'撤回清单持久化失败（{type(exc).__name__}）'
                self.last_error = msg
                return False, msg

    @property
    def touched_files(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(
                self._entries[k]['rel_path']
                for k in self._order
                if k in self._entries and not self._entries[k].get('restored')
            )

    @property
    def created_files(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(
                self._entries[k]['rel_path']
                for k in self._order
                if k in self._entries
                and not self._entries[k].get('restored')
                and not self._entries[k].get('existed')
            )

    @property
    def pending_files(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(
                self._entries[k]['rel_path']
                for k in self._order
                if k in self._entries
                and not self._entries[k].get('restored')
                and self._entries[k].get('state') == 'pending'
            )

    def has_valid_backup(self) -> bool:
        """Return True iff the manifest and every unrestored existing-file backup are intact on disk."""
        with self._lock:
            if not os.path.isfile(self.manifest_path):
                return False
            self._load_existing()
            if not self._entries:
                return False
            for k in self._order:
                entry = self._entries.get(k)
                if not entry or entry.get('restored'):
                    continue
                ok, _code, _err = self._verify_entry_backup_locked(entry)
                if not ok:
                    return False
            return True

    @classmethod
    def open_existing(
        cls,
        run_id: str,
        workspace_dir: str,
        *,
        checkpoint_root: str | None = None,
    ) -> 'ShadowCheckpointManager | None':
        """Reopen a persisted run checkpoint for ``workspace_dir`` (CWD-independent)."""
        root = os.path.abspath(checkpoint_root or _default_checkpoints_root())
        safe_id = ''.join(ch for ch in str(run_id or '') if ch.isalnum() or ch in ('-', '_'))[:64]
        if not safe_id:
            return None
        manifest = os.path.join(root, safe_id, 'manifest.json')
        if not os.path.isfile(manifest):
            return None
        mgr = cls(safe_id, workspace_dir=workspace_dir, checkpoint_root=root, active=False)
        ws_real = os.path.realpath(os.path.abspath(workspace_dir)) if workspace_dir else ''
        if mgr.workspace_dir and ws_real and os.path.normcase(mgr.workspace_dir) != os.path.normcase(ws_real):
            return None
        if not mgr._entries:
            return None
        return mgr

    @classmethod
    def list_workspace_runs(
        cls,
        workspace_dir: str,
        *,
        checkpoint_root: str | None = None,
        include_restored: bool = False,
    ) -> list[dict[str, Any]]:
        """Discover persisted runs (including interrupted WAL pending runs) for ``workspace_dir``."""
        root = os.path.abspath(checkpoint_root or _default_checkpoints_root())
        if not os.path.isdir(root):
            return []
        ws_real = os.path.normcase(os.path.realpath(os.path.abspath(workspace_dir))) if workspace_dir else ''
        found: list[dict[str, Any]] = []
        lock = _root_lock(root)
        with lock:
            try:
                names = os.listdir(root)
            except OSError:
                return []
            for name in names:
                full = os.path.join(root, name)
                manifest = os.path.join(full, 'manifest.json')
                if not os.path.isfile(manifest):
                    continue
                try:
                    with open(manifest, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                except (OSError, ValueError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                rec_ws = str(data.get('workspace_dir') or '')
                if ws_real and (not rec_ws or os.path.normcase(os.path.realpath(os.path.abspath(rec_ws))) != ws_real):
                    continue
                entries = [e for e in (data.get('entries') or ()) if isinstance(e, dict) and e.get('rel_path')]
                unrestored = [e for e in entries if not e.get('restored')]
                if not unrestored and not include_restored:
                    continue
                pending_files = [str(e['rel_path']) for e in unrestored if e.get('state') == 'pending']
                created_files = [str(e['rel_path']) for e in unrestored if not e.get('existed')]
                backup_intact = True
                for e in unrestored:
                    if e.get('existed'):
                        bf = os.path.join(full, str(e.get('backup_file') or ''))
                        if not e.get('backup_file') or not os.path.isfile(bf):
                            backup_intact = False
                            break
                found.append({
                    'run_id': str(data.get('run_id') or name),
                    'workspace_dir': rec_ws,
                    'status': str(data.get('status') or 'completed'),
                    'updated_at': str(data.get('updated_at') or ''),
                    'has_pending': bool(pending_files),
                    'pending_files': tuple(pending_files),
                    'touched_files': tuple(str(e['rel_path']) for e in unrestored),
                    'created_files': tuple(created_files),
                    'backup_intact': backup_intact,
                })
        found.sort(key=lambda item: item.get('updated_at') or '', reverse=True)
        return found

    def rollback_run(
        self,
        workspace_dir: str,
        *,
        force: bool = False,
        remove_created: bool = True,
    ) -> RollbackReport:
        """Restore files touched during this run (committed or interrupted WAL pending).

        - Pins this run during rollback so global pruning cannot touch its backups.
        - Verifies backup SHA-256 against ``before_sha256`` and verifies restored file SHA-256.
        - Preserves user edits and newly created files occupying a deleted path (reports conflicts).
        - Only removes files created during this turn when ``remove_created=True`` (or ``force=True``)
          and their current SHA-256 still matches the Agent-written version.
        - Persists ``restored=True`` immediately per entry so partial retries are idempotent
          and never rewrite already-restored files.
        """
        _pin_run_dir(self.root_dir, self.run_dir)
        try:
            with self._lock:
                ws_real = os.path.realpath(os.path.abspath(workspace_dir))
                if self.workspace_dir and os.path.normcase(self.workspace_dir) != os.path.normcase(ws_real):
                    return RollbackReport(
                        ok=False,
                        run_id=self.run_id,
                        errors=(f'工作区路径不匹配，拒绝跨工作区回滚：{workspace_dir}',),
                    )
                if os.path.isfile(self.manifest_path):
                    self._load_existing()

                restored: list[str] = []
                removed_created: list[str] = []
                already_restored: list[str] = []
                skipped_modified: list[str] = []
                skipped_created_unconfirmed: list[str] = []
                errors: list[str] = []
                details: list[dict[str, Any]] = []

                for key in reversed(list(self._order)):
                    entry = self._entries.get(key)
                    if not entry:
                        continue
                    rel = str(entry['rel_path'])
                    if entry.get('restored') is True:
                        already_restored.append(rel)
                        details.append({'path': rel, 'status': 'already_restored', 'reason': '此前已恢复，未重复改写'})
                        continue

                    ok, resolved, err = validate_path(rel, ws_real)
                    if not ok:
                        errors.append(f'{rel}: {err}')
                        details.append({'path': rel, 'status': 'error', 'reason': err})
                        continue

                    try:
                        cur_exists, cur_sha = _file_fingerprint(resolved)
                    except OSError as exc:
                        reason = type(exc).__name__
                        errors.append(f'{rel}: {reason}')
                        details.append({'path': rel, 'status': 'error', 'reason': reason})
                        continue

                    state = str(entry.get('state') or 'committed')
                    existed_before = bool(entry.get('existed'))
                    before_sha = entry.get('before_sha256')
                    committed_after = entry.get('last_after_sha256')
                    planned_after = entry.get('planned_after_sha256')
                    pending_op = entry.get('pending_op')

                    # Determine acceptable "Agent-produced" disk fingerprint(s) before rollback
                    if state == 'pending':
                        if existed_before:
                            # Crash happened before or after disk mutation!
                            if cur_exists and before_sha and cur_sha == before_sha:
                                # Crash happened before disk changed (or file already equals original): no rewrite needed!
                                entry['restored'] = True
                                entry['state'] = 'committed'
                                entry['pending_op'] = None
                                entry['planned_after_sha256'] = None
                                entry['restored_at'] = _now()
                                try:
                                    self._save_manifest()
                                except OSError as exc:
                                    errors.append(f'{rel}: 清单更新失败 ({type(exc).__name__})')
                                already_restored.append(rel)
                                details.append({
                                    'path': rel,
                                    'status': 'already_restored',
                                    'reason': '中断前未落盘，原文件保持未变',
                                    'sha256': cur_sha,
                                })
                                continue
                            expected_matches_delete = (pending_op == 'delete' and not cur_exists)
                            expected_matches_planned = (
                                pending_op != 'delete'
                                and bool(planned_after)
                                and cur_exists
                                and cur_sha == planned_after
                            )
                            expected_matches_prior = (
                                bool(entry.get('committed_once'))
                                and (
                                    (committed_after is None and not cur_exists)
                                    or (committed_after is not None and cur_exists and cur_sha == committed_after)
                                )
                            )
                            if not force and not (expected_matches_delete or expected_matches_planned or expected_matches_prior):
                                skipped_modified.append(rel)
                                details.append({
                                    'path': rel,
                                    'status': 'conflict',
                                    'reason': '中断后目标文件被外部修改或占用，已保留当前文件',
                                    'current_sha256': cur_sha if cur_exists else None,
                                })
                                continue
                            # Expected state verified for pending restore!
                            effective_expected_after = (
                                None if (not cur_exists) else cur_sha
                            )
                        else:
                            # Newly created file crashed before commit
                            if not cur_exists:
                                entry['restored'] = True
                                entry['state'] = 'committed'
                                entry['pending_op'] = None
                                entry['planned_after_sha256'] = None
                                entry['restored_at'] = _now()
                                try:
                                    self._save_manifest()
                                except OSError as exc:
                                    errors.append(f'{rel}: 清单更新失败 ({type(exc).__name__})')
                                already_restored.append(rel)
                                details.append({'path': rel, 'status': 'already_restored', 'reason': '中断前未创建文件'})
                                continue
                            matches_created = bool(planned_after) and cur_sha == planned_after
                            matches_prior = bool(entry.get('committed_once')) and bool(committed_after) and cur_sha == committed_after
                            if not force and not (matches_created or matches_prior):
                                skipped_modified.append(rel)
                                details.append({
                                    'path': rel,
                                    'status': 'conflict',
                                    'reason': '新建文件在中断后已变化，已保留当前文件',
                                    'current_sha256': cur_sha,
                                })
                                continue
                            effective_expected_after = cur_sha
                    else:
                        effective_expected_after = committed_after
                        if not force:
                            if effective_expected_after is None:
                                if cur_exists:
                                    skipped_modified.append(rel)
                                    details.append({
                                        'path': rel,
                                        'status': 'conflict',
                                        'reason': '原删除路径已被新文件占用，已保留新文件',
                                        'current_sha256': cur_sha,
                                    })
                                    continue
                            else:
                                if not cur_exists or cur_sha != effective_expected_after:
                                    skipped_modified.append(rel)
                                    details.append({
                                        'path': rel,
                                        'status': 'conflict',
                                        'reason': '文件已被用户后续编辑或移除，已跳过以保护当前内容',
                                        'current_sha256': cur_sha if cur_exists else None,
                                        'expected_sha256': effective_expected_after,
                                    })
                                    continue

                    try:
                        if not existed_before:
                            if not cur_exists:
                                entry['restored'] = True
                                entry['state'] = 'committed'
                                entry['pending_op'] = None
                                entry['planned_after_sha256'] = None
                                entry['restored_at'] = _now()
                                try:
                                    self._save_manifest()
                                except OSError as exc:
                                    errors.append(f'{rel}: 清单更新失败 ({type(exc).__name__})')
                                already_restored.append(rel)
                                details.append({'path': rel, 'status': 'already_restored', 'reason': '本轮新建文件已不存在'})
                                continue
                            if not remove_created and not force:
                                skipped_created_unconfirmed.append(rel)
                                details.append({
                                    'path': rel,
                                    'status': 'skipped_created_unconfirmed',
                                    'reason': '本轮新建文件需用户确认后才移除，当前已保留',
                                    'current_sha256': cur_sha,
                                })
                                continue
                            if force:
                                os.unlink(resolved)
                            else:
                                q_res = _quarantine_and_delete_file(
                                    rel,
                                    resolved,
                                    str(effective_expected_after or ''),
                                    workspace_dir=ws_real,
                                )
                                if not q_res.get('ok'):
                                    if q_res.get('file_changed'):
                                        skipped_modified.append(rel)
                                        details.append({
                                            'path': rel,
                                            'status': 'conflict',
                                            'reason': str(q_res.get('error') or '新建文件在移除前发生变化'),
                                        })
                                    else:
                                        errors.append(f'{rel}: {q_res.get("error") or "移除新建文件失败"}')
                                        details.append({'path': rel, 'status': 'error', 'reason': str(q_res.get('error') or '')})
                                    continue
                            entry['restored'] = True
                            entry['state'] = 'committed'
                            entry['pending_op'] = None
                            entry['planned_after_sha256'] = None
                            entry['restored_at'] = _now()
                            try:
                                self._save_manifest()
                            except OSError as exc:
                                errors.append(f'{rel}: 文件已删除恢复但清单更新失败 ({type(exc).__name__})')
                            removed_created.append(rel)
                            restored.append(rel)
                            details.append({
                                'path': rel,
                                'status': 'removed_created',
                                'reason': '已移除本轮新建且未经用户改动的文件',
                                'removed_sha256': cur_sha,
                            })
                        else:
                            ok_bak, _code_bak, err_bak = self._verify_entry_backup_locked(entry)
                            if not ok_bak:
                                errors.append(f'{rel}: {err_bak}')
                                details.append({'path': rel, 'status': 'error', 'reason': err_bak})
                                continue
                            backup_path = os.path.join(self.run_dir, str(entry.get('backup_file') or ''))
                            parent = os.path.dirname(resolved)
                            if not _is_within_workspace(parent, ws_real):
                                errors.append(f'{rel}: 目标目录越界')
                                details.append({'path': rel, 'status': 'error', 'reason': '目标目录越界'})
                                continue
                            with open(backup_path, 'rb') as src:
                                orig_bytes = src.read()
                            actual_backup_sha = hashlib.sha256(orig_bytes).hexdigest()
                            if before_sha and actual_backup_sha != before_sha:
                                errors.append(f'{rel}: 备份文件校验和损坏，已中止覆盖原文件')
                                details.append({'path': rel, 'status': 'error', 'reason': '备份文件校验和损坏'})
                                continue
                            os.makedirs(parent, exist_ok=True)
                            # Re-verify current disk state immediately prior to write/create
                            re_exists, re_sha = _file_fingerprint(resolved)
                            if not force:
                                if effective_expected_after is None:
                                    if re_exists:
                                        skipped_modified.append(rel)
                                        details.append({
                                            'path': rel,
                                            'status': 'conflict',
                                            'reason': '原删除路径已被新文件占用，已保留新文件',
                                            'current_sha256': re_sha,
                                        })
                                        continue
                                else:
                                    if not re_exists or re_sha != effective_expected_after:
                                        skipped_modified.append(rel)
                                        details.append({
                                            'path': rel,
                                            'status': 'conflict',
                                            'reason': '恢复前检测到目标文件发生变化，已保留当前文件',
                                            'current_sha256': re_sha if re_exists else None,
                                        })
                                        continue
                            if effective_expected_after is None and not force:
                                # Exclusive create guarantees we NEVER clobber a file created concurrently!
                                try:
                                    _create_exclusive_file(resolved, orig_bytes)
                                except FileExistsError:
                                    skipped_modified.append(rel)
                                    details.append({
                                        'path': rel,
                                        'status': 'conflict',
                                        'reason': '并发写入已占用原删除路径，已保留新文件',
                                    })
                                    continue
                            else:
                                fd, tmp = tempfile.mkstemp(prefix='.pengtools-rb-', suffix='.tmp', dir=parent)
                                try:
                                    with os.fdopen(fd, 'wb') as out:
                                        out.write(orig_bytes)
                                        out.flush()
                                        os.fsync(out.fileno())
                                    os.replace(tmp, resolved)
                                finally:
                                    if os.path.exists(tmp):
                                        try:
                                            os.unlink(tmp)
                                        except OSError:
                                            pass
                            # Verify restored bytes match before_sha256
                            post_exists, post_sha = _file_fingerprint(resolved)
                            if not post_exists or (before_sha and post_sha != before_sha):
                                errors.append(f'{rel}: 恢复后校验和不一致')
                                details.append({
                                    'path': rel,
                                    'status': 'error',
                                    'reason': '恢复后校验和不一致',
                                    'expected_sha256': before_sha,
                                    'actual_sha256': post_sha if post_exists else None,
                                })
                                continue
                            entry['restored'] = True
                            entry['state'] = 'committed'
                            entry['pending_op'] = None
                            entry['planned_after_sha256'] = None
                            entry['restored_at'] = _now()
                            try:
                                self._save_manifest()
                            except OSError as exc:
                                errors.append(f'{rel}: 文件已恢复但清单更新失败 ({type(exc).__name__})')
                            restored.append(rel)
                            details.append({
                                'path': rel,
                                'status': 'restored',
                                'before_sha256': before_sha,
                                'restored_sha256': post_sha,
                                'previous_disk_sha256': cur_sha if cur_exists else None,
                            })
                    except OSError as exc:
                        reason = type(exc).__name__
                        errors.append(f'{rel}: {reason}')
                        details.append({'path': rel, 'status': 'error', 'reason': reason})

                all_done = not errors and not skipped_modified and not skipped_created_unconfirmed
                if all_done and os.path.isfile(self.manifest_path):
                    self._status = 'rolled_back'
                    try:
                        self._save_manifest()
                    except OSError:
                        pass

                return RollbackReport(
                    ok=all_done,
                    run_id=self.run_id,
                    restored=tuple(restored),
                    skipped_modified=tuple(skipped_modified),
                    errors=tuple(errors),
                    already_restored=tuple(already_restored),
                    removed_created=tuple(removed_created),
                    skipped_created_unconfirmed=tuple(skipped_created_unconfirmed),
                    details=tuple(details),
                )
        finally:
            _unpin_run_dir(self.root_dir, self.run_dir)

    def cleanup(self) -> None:
        with self._lock:
            if self._pinned:
                _unpin_run_dir(self.root_dir, self.run_dir)
                self._pinned = False
            if os.path.isdir(self.run_dir):
                shutil.rmtree(self.run_dir, ignore_errors=True)
            self._entries.clear()
            self._order.clear()
            self._bytes_used = 0


__all__ = [
    "CheckpointBackupReceipt",
    "MAX_CHECKPOINT_RUN_BYTES",
    "MAX_CHECKPOINT_TOTAL_BYTES",
    "MAX_CHECKPOINT_TOTAL_RUNS",
    "PathGrantMap",
    "RollbackReport",
    "ShadowCheckpointManager",
]
