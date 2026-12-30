# -*- coding: utf-8 -*-
"""AI 代码合并预写日志（Write-Ahead Journal）、文件全量指纹与 SVN 属性快照（Stage 3A）。

严格遵循设计定稿第 7 节与第 8.3 节要求：
- 所有日志与快照存放在目标工作副本外部（`CODE_MERGE_TASKS_DIR`），绝不污染工作副本；
- 禁止保存环境配置明文、差异块明文、属性明文、凭据或生产内容，自由文本摘要严格脱敏限长；
- 活动索引 `active_index.json` 损坏时 fail-closed 报错并保留原文件，绝不用空字典静默覆盖；
- 合并建账强制绑定已通过的 Stage 1 + Stage 2 审批报告（含项目、方向、源/目标、选版与基线修订一致校验）；
- 确认更新独立记录并强制校验更新后修订号精确等于确认版本、同步作废旧审批；
- 写前核验工作副本连续性（批次间外部修改立即阻断）、严格按 `planned_batches` 顺序推进、禁止重复批次或跨未选区间；
- 冲突辅助文件严格来自真实 `svn info --xml` 冲突元数据，严禁按文件名后缀猜测。
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import os
import re
import socket
import tempfile
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from config import CODE_MERGE_TASKS_DIR
from tools.code_merge.models import (
    CONFIRMABLE_LOGIC_RISK_CODES,
    NON_CONFIRMABLE_LOGIC_RISK_CODES,
    Stage1PreflightReport,
    Stage2AnalysisReport,
    SvnStatusEntry,
    SvnWorkingCopySnapshot,
    compute_logic_risk_confirmation_id,
    compute_preflight_snapshot_fingerprint,
)
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    canonical_svn_url,
    get_path_conflict_aux_files,
    get_properties,
    get_single_path_status_entry,
    get_working_copy_snapshot,
    redact_sensitive_text,
    redact_svn_url,
)
from tools.code_merge.svn_write_guard import (
    detect_leftover_conflict_markers,
    get_process_create_time,
    normalize_wc_key,
    resolve_safe_wc_path,
)

JOURNAL_SCHEMA_VERSION = 2

# 严禁出现在持久化预写日志中的明文字段名（防止敏感配置或代码明文误入日志）
_FORBIDDEN_JOURNAL_KEYS = frozenset({
    'content',
    'raw_content',
    'raw_text',
    'diff_text',
    'hunk_text',
    'file_text',
    'env_value',
    'password',
    'passwd',
    'secret',
    'token',
    'api_key',
    'prop_value',
    'value_text',
    'value_bytes',
})

# 清洗日志自由摘要中的潜在 `key=value` / `key: value` 配置片段与凭据
_KV_LEAK_RE = re.compile(
    r'(?i)\b([a-z0-9_.-]*(?:pass|pwd|secret|token|key|jdbc|dsn|auth|cookie|credential)[a-z0-9_.-]*)\s*([=:])\s*\S+'
)


class JournalPersistenceError(RuntimeError):
    """预写日志或索引无法可靠持久化（按设计定稿必须立即停止后续写入）。"""


class JournalIntegrityError(RuntimeError):
    """预写日志格式损坏、审批绑定不一致、连续性断裂或基线条件不满足。"""


class ConflictMetadataError(CodeMergeSvnError):
    """SVN 冲突元数据查询失败或不完整（fail-closed：禁止自动撤销对应冲突文件）。"""


_TERMINAL_TASK_STATES = frozenset({'manual_takeover', 'rolled_back', 'aborted'})


def compute_expected_props_sha256(props_bytes_map: dict[str, bytes | str]) -> dict[str, str]:
    """根据独立推导的期望 SVN 属性名与属性值字节计算 `prop_name -> sha256` 映射（零属性明文落盘）。"""
    out: dict[str, str] = {}
    for k, v in (props_bytes_map or {}).items():
        raw = v if isinstance(v, bytes) else str(v).encode('utf-8')
        out[str(k)] = compute_bytes_sha256(raw)
    return dict(sorted(out.items()))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _normalize_rel_path(rel_path: str) -> str:
    norm = str(rel_path or '').replace('\\', '/').strip().strip('/')
    return '' if norm == '.' else norm


def sanitize_journal_summary(text: str, *, max_len: int = 240) -> str:
    """对写入预写日志的诊断/错误摘要进行严格脱敏与截断，防止配置原文或凭据落盘。"""
    cleaned = redact_sensitive_text(str(text or ''))
    cleaned = _KV_LEAK_RE.sub(r'\1\2<REDACTED>', cleaned)
    cleaned = ' '.join(cleaned.splitlines()).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len - 1] + '…'
    return cleaned


def compute_bytes_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def compute_file_sha256_full(abs_path: str) -> tuple[str, int]:
    """流式读取完整文件并计算全量 64 位十六进制 SHA-256 指纹与字节大小（不截断大文件）。"""
    hasher = hashlib.sha256()
    total = 0
    with open(abs_path, 'rb') as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _assert_no_forbidden_plaintext(obj: object, *, path: str = '$') -> None:
    """写入前递归断言日志结构中不包含任何明文内容或凭据字段。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_JOURNAL_KEYS:
                raise JournalIntegrityError(f'预写日志包含禁止持久化的明文字段 `{path}.{key_str}`。')
            _assert_no_forbidden_plaintext(v, path=f'{path}.{key_str}')
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_plaintext(item, path=f'{path}[{idx}]')


def _atomic_write_json_strict(target_path: str, payload: dict) -> None:
    """校验无明文后原子 fsync 写入 JSON；失败统一抛出 JournalPersistenceError。"""
    _assert_no_forbidden_plaintext(payload)
    directory = os.path.dirname(os.path.abspath(target_path)) or '.'
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise JournalPersistenceError(
            f'无法创建预写日志目录 `{directory}`：{sanitize_journal_summary(str(exc))}'
        ) from exc

    temp_path = ''
    try:
        fd, temp_path = tempfile.mkstemp(prefix='.merge-journal-', suffix='.tmp', dir=directory, text=True)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        last_replace_err: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(temp_path, target_path)
                last_replace_err = None
                break
            except PermissionError as exc:
                if getattr(exc, 'winerror', None) in (5, 32) or exc.errno == errno.EACCES:
                    last_replace_err = exc
                    if attempt < 9:
                        time.sleep(min(0.04, 0.01 * (attempt + 1)))
                        continue
                raise
        if last_replace_err is not None:
            raise last_replace_err
    except Exception as exc:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise JournalPersistenceError(
            f'预写日志持久化失败（已阻断后续写入）：{sanitize_journal_summary(str(exc))}'
        ) from exc


def capture_wc_all_props_sha256(
    wc_root: str,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> dict[str, dict[str, str]]:
    """递归读取工作副本全部 SVN 属性并仅保留 `rel_path -> {prop_name: sha256}` 指纹（零属性明文）。"""
    abs_root = os.path.abspath(wc_root)
    raw_props = get_properties(abs_root, recursive=True, cancel_token=cancel_token)
    result: dict[str, dict[str, str]] = {}
    for prop in raw_props:
        raw_p = prop.path
        abs_p = raw_p if os.path.isabs(raw_p) else os.path.abspath(os.path.join(abs_root, raw_p))
        try:
            rel = os.path.relpath(abs_p, abs_root)
        except ValueError:
            rel = raw_p
        norm_rel = _normalize_rel_path(rel)
        prop_map = result.setdefault(norm_rel, {})
        prop_map[prop.name] = compute_bytes_sha256(prop.value_bytes)
    for rel_key in list(result.keys()):
        result[rel_key] = dict(sorted(result[rel_key].items()))
    return dict(sorted(result.items()))


def capture_single_path_props_sha256(
    wc_root: str,
    rel_path: str,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> dict[str, str]:
    """非递归读取单个路径的 SVN 属性指纹（避免大仓逐路径全量扫描）。"""
    _norm_rel, target_abs = resolve_safe_wc_path(wc_root, rel_path)
    try:
        raw_props = get_properties(target_abs, recursive=False, cancel_token=cancel_token)
    except CodeMergeSvnError as exc:
        # 未跟踪或不存在路径无 SVN 属性，其余错误继续抛出
        err_l = (exc.stderr_text or str(exc)).lower()
        if any(tok in err_l for tok in ('w155010', 'w200005', 'not under version control', 'was not found')):
            return {}
        raise
    result: dict[str, str] = {}
    for prop in raw_props:
        result[prop.name] = compute_bytes_sha256(prop.value_bytes)
    return dict(sorted(result.items()))


@dataclass(frozen=True)
class PathStateSnapshot:
    """单个文件或目录在某一时刻的内容指纹、SVN 状态与属性指纹快照（无明文）。"""

    relative_path: str
    exists: bool
    node_kind: str  # 'file' | 'dir' | 'missing'
    content_sha256: str = ''
    file_size: int = 0
    wc_item: str = 'normal'
    wc_props: str = 'none'
    wc_revision: int | None = None
    wc_copied: bool = False
    wc_switched: bool = False
    wc_tree_conflicted: bool = False
    moved_from: str = ''
    moved_to: str = ''
    props_sha256: dict[str, str] = field(default_factory=dict)
    conflict_aux_paths: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            'relative_path': self.relative_path,
            'exists': bool(self.exists),
            'node_kind': self.node_kind,
            'content_sha256': self.content_sha256,
            'file_size': int(self.file_size),
            'wc_item': self.wc_item,
            'wc_props': self.wc_props,
            'wc_revision': self.wc_revision,
            'wc_copied': bool(self.wc_copied),
            'wc_switched': bool(self.wc_switched),
            'wc_tree_conflicted': bool(self.wc_tree_conflicted),
            'moved_from': self.moved_from,
            'moved_to': self.moved_to,
            'props_sha256': dict(sorted(self.props_sha256.items())),
            'conflict_aux_paths': list(self.conflict_aux_paths),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'PathStateSnapshot':
        raw_props = data.get('props_sha256') or {}
        props = {str(k): str(v) for k, v in raw_props.items()} if isinstance(raw_props, dict) else {}
        wc_rev = data.get('wc_revision')
        return cls(
            relative_path=_normalize_rel_path(data.get('relative_path') or ''),
            exists=bool(data.get('exists')),
            node_kind=str(data.get('node_kind') or 'missing'),
            content_sha256=str(data.get('content_sha256') or ''),
            file_size=int(data.get('file_size') or 0),
            wc_item=str(data.get('wc_item') or 'none'),
            wc_props=str(data.get('wc_props') or 'none'),
            wc_revision=int(wc_rev) if wc_rev is not None else None,
            wc_copied=bool(data.get('wc_copied')),
            wc_switched=bool(data.get('wc_switched')),
            wc_tree_conflicted=bool(data.get('wc_tree_conflicted')),
            moved_from=_normalize_rel_path(data.get('moved_from') or ''),
            moved_to=_normalize_rel_path(data.get('moved_to') or ''),
            props_sha256=dict(sorted(props.items())),
            conflict_aux_paths=tuple(_normalize_rel_path(p) for p in (data.get('conflict_aux_paths') or ())),
        )


def _build_snapshot_from_entry(
    abs_root: str,
    norm_rel: str,
    abs_target: str,
    entry: SvnStatusEntry | None,
    props_sha256: dict[str, str],
    *,
    cancel_token: SvnCancelToken | None = None,
) -> PathStateSnapshot:
    exists = os.path.exists(abs_target)
    if exists and os.path.isdir(abs_target):
        node_kind = 'dir'
        sha = ''
        fsize = 0
    elif exists and os.path.isfile(abs_target):
        node_kind = 'file'
        sha, fsize = compute_file_sha256_full(abs_target)
    else:
        node_kind = 'missing'
        sha = ''
        fsize = 0

    # P0-02：仅在 SVN 真实报告正文或属性冲突时，通过 `svn info --xml` 冲突元数据读取辅助文件，失败直接抛出 ConflictMetadataError！
    aux_paths: tuple[str, ...] = ()
    if entry is not None and (entry.wc_item == 'conflicted' or entry.wc_props == 'conflicted'):
        try:
            aux_paths = get_path_conflict_aux_files(
                abs_root,
                abs_target,
                wc_item=entry.wc_item,
                wc_props=entry.wc_props,
                is_dir=(node_kind == 'dir'),
                cancel_token=cancel_token,
            )
        except CodeMergeSvnError as exc:
            raise ConflictMetadataError(
                str(exc),
                returncode=exc.returncode,
                command=exc.command,
                stderr_text=exc.stderr_text,
                stdout_text=exc.stdout_text,
            ) from exc

    return PathStateSnapshot(
        relative_path=norm_rel,
        exists=exists,
        node_kind=node_kind,
        content_sha256=sha,
        file_size=fsize,
        wc_item=entry.wc_item if entry is not None else ('none' if not exists else 'unversioned'),
        wc_props=entry.wc_props if entry is not None else 'none',
        wc_revision=entry.wc_revision if entry is not None else None,
        wc_copied=bool(entry.wc_copied) if entry is not None else False,
        wc_switched=bool(entry.wc_switched) if entry is not None else False,
        wc_tree_conflicted=bool(entry.wc_tree_conflicted) if entry is not None else False,
        moved_from=entry.moved_from if entry is not None else '',
        moved_to=entry.moved_to if entry is not None else '',
        props_sha256=dict(sorted(props_sha256.items())),
        conflict_aux_paths=aux_paths,
    )


def capture_path_snapshot(
    wc_root: str,
    rel_path: str,
    *,
    wc_snapshot: SvnWorkingCopySnapshot | None = None,
    all_props_sha256: dict[str, dict[str, str]] | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> PathStateSnapshot:
    """采集工作副本内单个路径（含根目录 `""`）的实时全量指纹与 SVN 状态快照（强制目录边界与联接安全校验）。"""
    norm_rel, abs_target = resolve_safe_wc_path(wc_root, rel_path)
    abs_root = os.path.abspath(wc_root)

    if wc_snapshot is None and all_props_sha256 is None:
        return capture_single_path_snapshot(abs_root, norm_rel, cancel_token=cancel_token)

    snap = wc_snapshot or get_working_copy_snapshot(abs_root, check_remote=False, cancel_token=cancel_token)
    props_map = all_props_sha256 if all_props_sha256 is not None else capture_wc_all_props_sha256(abs_root, cancel_token=cancel_token)
    status_by_path = {_normalize_rel_path(e.path): e for e in snap.entries}
    entry = status_by_path.get(norm_rel)
    return _build_snapshot_from_entry(
        abs_root,
        norm_rel,
        abs_target,
        entry,
        props_map.get(norm_rel) or {},
        cancel_token=cancel_token,
    )


def capture_single_path_snapshot(
    wc_root: str,
    rel_path: str,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> PathStateSnapshot:
    """O(1) 单路径实时状态、内容与属性快照（不触发全仓扫描，用于大仓逐路径回滚前二次核验）。"""
    norm_rel, abs_target = resolve_safe_wc_path(wc_root, rel_path)
    abs_root = os.path.abspath(wc_root)
    entry = get_single_path_status_entry(abs_root, abs_target, cancel_token=cancel_token)
    props = (
        capture_single_path_props_sha256(abs_root, norm_rel, cancel_token=cancel_token)
        if entry is not None and entry.wc_item != 'unversioned'
        else {}
    )
    return _build_snapshot_from_entry(
        abs_root,
        norm_rel,
        abs_target,
        entry,
        props,
        cancel_token=cancel_token,
    )


@dataclass(frozen=True)
class BaselineSnapshot:
    """合并任务开始前（确认更新后且干净）的恢复基准快照。"""

    wc_path: str
    target_url: str
    repo_uuid: str
    repo_root_url: str
    wc_revision: int
    captured_at: str
    tracked_props_sha256: dict[str, dict[str, str]] = field(default_factory=dict)
    unversioned_paths_at_start: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            'wc_path': self.wc_path,
            'target_url': redact_svn_url(self.target_url),
            'repo_uuid': self.repo_uuid,
            'repo_root_url': redact_svn_url(self.repo_root_url),
            'wc_revision': int(self.wc_revision),
            'captured_at': self.captured_at,
            'tracked_props_sha256': {
                k: dict(sorted(v.items())) for k, v in sorted(self.tracked_props_sha256.items())
            },
            'unversioned_paths_at_start': list(self.unversioned_paths_at_start),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'BaselineSnapshot':
        raw_tp = data.get('tracked_props_sha256') or {}
        tp: dict[str, dict[str, str]] = {}
        if isinstance(raw_tp, dict):
            for p, pm in raw_tp.items():
                if isinstance(pm, dict):
                    tp[_normalize_rel_path(p)] = {str(k): str(v) for k, v in pm.items()}
        return cls(
            wc_path=str(data.get('wc_path') or ''),
            target_url=str(data.get('target_url') or ''),
            repo_uuid=str(data.get('repo_uuid') or ''),
            repo_root_url=str(data.get('repo_root_url') or ''),
            wc_revision=int(data.get('wc_revision') or 0),
            captured_at=str(data.get('captured_at') or ''),
            tracked_props_sha256=tp,
            unversioned_paths_at_start=tuple(
                sorted({_normalize_rel_path(p) for p in (data.get('unversioned_paths_at_start') or ()) if str(p).strip()})
            ),
        )


@dataclass(frozen=True)
class UpdateIntentRecord:
    """确认更新目标工作副本的独立意图/结果记录（与合并批次严格分开，回滚绝不撤销已同步同事更新）。"""

    update_id: str
    pre_wc_revision: int
    confirmed_target_revision: int
    status: str  # 'intent_logged' | 'completed' | 'failed' | 'interrupted'
    recorded_at: str
    completed_at: str = ''
    post_wc_revision: int | None = None
    error_code: str = ''
    error_summary: str = ''

    def to_dict(self) -> dict:
        return {
            'update_id': self.update_id,
            'pre_wc_revision': int(self.pre_wc_revision),
            'confirmed_target_revision': int(self.confirmed_target_revision),
            'status': self.status,
            'recorded_at': self.recorded_at,
            'completed_at': self.completed_at,
            'post_wc_revision': self.post_wc_revision,
            'error_code': self.error_code,
            'error_summary': sanitize_journal_summary(self.error_summary),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'UpdateIntentRecord':
        post_rev = data.get('post_wc_revision')
        return cls(
            update_id=str(data.get('update_id') or ''),
            pre_wc_revision=int(data.get('pre_wc_revision') or 0),
            confirmed_target_revision=int(data.get('confirmed_target_revision') or 0),
            status=str(data.get('status') or 'interrupted'),
            recorded_at=str(data.get('recorded_at') or ''),
            completed_at=str(data.get('completed_at') or ''),
            post_wc_revision=int(post_rev) if post_rev is not None else None,
            error_code=str(data.get('error_code') or ''),
            error_summary=str(data.get('error_summary') or ''),
        )


@dataclass(frozen=True)
class PlannedBatchSpec:
    """单个获批执行批次的强约束规范（绑定修订范围、允许执行模式、源 peg 版本、批准/排除路径与同文件拆分清单）。"""

    revisions: tuple[int, ...]
    allowed_modes: tuple[str, ...] = ('native_merge', 'partial_hunk_apply')
    requires_partial_hunk_apply: bool = False
    approved_paths: tuple[str, ...] = ()
    excluded_paths: tuple[str, ...] = ()
    same_file_split_paths: tuple[str, ...] = ()
    source_peg_rev: int = 0
    approved_hunk_ids: tuple[str, ...] = ()
    excluded_hunk_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            'revisions': [int(r) for r in self.revisions],
            'allowed_modes': list(self.allowed_modes),
            'requires_partial_hunk_apply': bool(self.requires_partial_hunk_apply),
            'approved_paths': list(self.approved_paths),
            'excluded_paths': list(self.excluded_paths),
            'same_file_split_paths': list(self.same_file_split_paths),
            'source_peg_rev': int(self.source_peg_rev),
            'approved_hunk_ids': list(self.approved_hunk_ids),
            'excluded_hunk_ids': list(self.excluded_hunk_ids),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'PlannedBatchSpec':
        return cls(
            revisions=tuple(int(r) for r in (data.get('revisions') or ())),
            allowed_modes=tuple(str(m) for m in (data.get('allowed_modes') or ('native_merge', 'partial_hunk_apply'))),
            requires_partial_hunk_apply=bool(data.get('requires_partial_hunk_apply', False)),
            approved_paths=tuple(_normalize_rel_path(p) for p in (data.get('approved_paths') or ())),
            excluded_paths=tuple(_normalize_rel_path(p) for p in (data.get('excluded_paths') or ())),
            same_file_split_paths=tuple(_normalize_rel_path(p) for p in (data.get('same_file_split_paths') or ())),
            source_peg_rev=int(data.get('source_peg_rev') or 0),
            approved_hunk_ids=tuple(str(h) for h in (data.get('approved_hunk_ids') or ())),
            excluded_hunk_ids=tuple(str(h) for h in (data.get('excluded_hunk_ids') or ())),
        )


@dataclass(frozen=True)
class BatchJournalRecord:
    """单批合并的预写意图与核实结果记录（写前落盘意图，写后仅认领有独立写后证据且未污染的路径）。"""

    batch_id: str
    batch_index: int
    source_revisions: tuple[int, ...]
    mode: str  # 'native_merge' | 'partial_hunk_apply'
    source_url: str
    source_peg_rev: int
    merge_left_rev: int | None = None
    merge_right_rev: int | None = None
    intended_paths: tuple[str, ...] = ()
    intended_hunk_ids: tuple[str, ...] = ()
    pre_batch_snapshots: dict[str, PathStateSnapshot] = field(default_factory=dict)
    status: str = 'intent_logged'  # 'intent_logged' | 'executing' | 'completed' | 'paused_conflict' | 'failed' | 'interrupted_unknown'
    post_batch_snapshots: dict[str, PathStateSnapshot] = field(default_factory=dict)
    actual_changed_paths: tuple[str, ...] = ()
    applied_hunk_ids: tuple[str, ...] = ()
    contaminated_paths: tuple[str, ...] = ()
    unverified_paths: tuple[str, ...] = ()
    unverified_unversioned_paths: tuple[str, ...] = ()
    external_unattributed_paths: tuple[str, ...] = ()
    manual_resolved_paths: tuple[str, ...] = ()
    ai_resolved_paths: tuple[str, ...] = ()
    created_unversioned_paths: dict[str, str] = field(default_factory=dict)  # rel_path -> sha256
    error_code: str = ''
    error_summary: str = ''
    started_at: str = ''
    finished_at: str = ''

    def to_dict(self) -> dict:
        return {
            'batch_id': self.batch_id,
            'batch_index': int(self.batch_index),
            'source_revisions': [int(r) for r in self.source_revisions],
            'mode': self.mode,
            'source_url': redact_svn_url(self.source_url),
            'source_peg_rev': int(self.source_peg_rev),
            'merge_left_rev': self.merge_left_rev,
            'merge_right_rev': self.merge_right_rev,
            'intended_paths': list(self.intended_paths),
            'intended_hunk_ids': list(self.intended_hunk_ids),
            'pre_batch_snapshots': {k: v.to_dict() for k, v in sorted(self.pre_batch_snapshots.items())},
            'status': self.status,
            'post_batch_snapshots': {k: v.to_dict() for k, v in sorted(self.post_batch_snapshots.items())},
            'actual_changed_paths': list(self.actual_changed_paths),
            'applied_hunk_ids': list(self.applied_hunk_ids),
            'contaminated_paths': list(self.contaminated_paths),
            'unverified_paths': list(self.unverified_paths),
            'unverified_unversioned_paths': list(self.unverified_unversioned_paths),
            'external_unattributed_paths': list(self.external_unattributed_paths),
            'manual_resolved_paths': list(self.manual_resolved_paths),
            'ai_resolved_paths': list(self.ai_resolved_paths),
            'created_unversioned_paths': dict(sorted(self.created_unversioned_paths.items())),
            'error_code': self.error_code,
            'error_summary': sanitize_journal_summary(self.error_summary),
            'started_at': self.started_at,
            'finished_at': self.finished_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'BatchJournalRecord':
        raw_pre = data.get('pre_batch_snapshots') or {}
        raw_post = data.get('post_batch_snapshots') or {}
        raw_created = data.get('created_unversioned_paths') or {}
        ml = data.get('merge_left_rev')
        mr = data.get('merge_right_rev')
        return cls(
            batch_id=str(data.get('batch_id') or ''),
            batch_index=int(data.get('batch_index') or 0),
            source_revisions=tuple(int(r) for r in (data.get('source_revisions') or ())),
            mode=str(data.get('mode') or 'native_merge'),
            source_url=str(data.get('source_url') or ''),
            source_peg_rev=int(data.get('source_peg_rev') or 0),
            merge_left_rev=int(ml) if ml is not None else None,
            merge_right_rev=int(mr) if mr is not None else None,
            intended_paths=tuple(_normalize_rel_path(p) for p in (data.get('intended_paths') or ())),
            intended_hunk_ids=tuple(str(h) for h in (data.get('intended_hunk_ids') or ())),
            pre_batch_snapshots={
                _normalize_rel_path(k): PathStateSnapshot.from_dict(v)
                for k, v in raw_pre.items()
                if isinstance(v, dict)
            },
            status=str(data.get('status') or 'interrupted_unknown'),
            post_batch_snapshots={
                _normalize_rel_path(k): PathStateSnapshot.from_dict(v)
                for k, v in raw_post.items()
                if isinstance(v, dict)
            },
            actual_changed_paths=tuple(_normalize_rel_path(p) for p in (data.get('actual_changed_paths') or ())),
            applied_hunk_ids=tuple(str(h) for h in (data.get('applied_hunk_ids') or ())),
            contaminated_paths=tuple(_normalize_rel_path(p) for p in (data.get('contaminated_paths') or ())),
            unverified_paths=tuple(_normalize_rel_path(p) for p in (data.get('unverified_paths') or ())),
            unverified_unversioned_paths=tuple(_normalize_rel_path(p) for p in (data.get('unverified_unversioned_paths') or ())),
            external_unattributed_paths=tuple(_normalize_rel_path(p) for p in (data.get('external_unattributed_paths') or ())),
            manual_resolved_paths=tuple(_normalize_rel_path(p) for p in (data.get('manual_resolved_paths') or ())),
            ai_resolved_paths=tuple(_normalize_rel_path(p) for p in (data.get('ai_resolved_paths') or ())),
            created_unversioned_paths={
                _normalize_rel_path(k): str(v) for k, v in raw_created.items()
            } if isinstance(raw_created, dict) else {},
            error_code=str(data.get('error_code') or ''),
            error_summary=str(data.get('error_summary') or ''),
            started_at=str(data.get('started_at') or ''),
            finished_at=str(data.get('finished_at') or ''),
        )


@dataclass(frozen=True)
class RollbackJournalRecord:
    """回滚操作自身的可持久化进度记录（回滚中断或中途漂移停机时完整保留已完成与剩余路径）。"""

    rollback_id: str
    preview_fingerprint: str
    status: str  # 'intent_logged' | 'executing' | 'completed' | 'partial_completed' | 'interrupted' | 'aborted_drift'
    planned_paths: tuple[str, ...] = ()
    reverted_paths: tuple[str, ...] = ()
    in_flight_paths: tuple[str, ...] = ()
    in_flight_paths_tracked: bool = True
    skipped_paths: tuple[str, ...] = ()
    failed_paths: dict[str, str] = field(default_factory=dict)
    started_at: str = ''
    finished_at: str = ''
    summary: str = ''

    def to_dict(self) -> dict:
        payload = {
            'rollback_id': self.rollback_id,
            'preview_fingerprint': self.preview_fingerprint,
            'status': self.status,
            'planned_paths': list(self.planned_paths),
            'reverted_paths': list(self.reverted_paths),
            'skipped_paths': list(self.skipped_paths),
            'failed_paths': {k: sanitize_journal_summary(v) for k, v in sorted(self.failed_paths.items())},
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'summary': sanitize_journal_summary(self.summary),
        }
        # P0-B：保留旧版 v2 缺键语义（未追踪过在途项的记录绝不在二次保存时被写为空数组 [] 解除保护）
        if self.in_flight_paths_tracked or self.in_flight_paths:
            payload['in_flight_paths'] = list(self.in_flight_paths)
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> 'RollbackJournalRecord':
        raw_fail = data.get('failed_paths') or {}
        has_in_flight_key = 'in_flight_paths' in data
        raw_in_flight = data.get('in_flight_paths') or ()
        return cls(
            rollback_id=str(data.get('rollback_id') or ''),
            preview_fingerprint=str(data.get('preview_fingerprint') or ''),
            status=str(data.get('status') or 'interrupted'),
            planned_paths=tuple(_normalize_rel_path(p) for p in (data.get('planned_paths') or ())),
            reverted_paths=tuple(_normalize_rel_path(p) for p in (data.get('reverted_paths') or ())),
            in_flight_paths=tuple(_normalize_rel_path(p) for p in raw_in_flight),
            in_flight_paths_tracked=has_in_flight_key,
            skipped_paths=tuple(_normalize_rel_path(p) for p in (data.get('skipped_paths') or ())),
            failed_paths={
                _normalize_rel_path(k): str(v) for k, v in raw_fail.items()
            } if isinstance(raw_fail, dict) else {},
            started_at=str(data.get('started_at') or ''),
            finished_at=str(data.get('finished_at') or ''),
            summary=str(data.get('summary') or ''),
        )


@dataclass(frozen=True)
class MergeTaskJournal:
    """单次需求合并任务的完整预写日志（持久化于目标工作副本外部，含单调版本号与 Stage 2 审批绑定）。"""

    task_id: str
    project_id: str
    direction_id: str
    source_url: str
    source_repo_uuid: str
    target_url: str
    target_wc_path: str
    selected_revisions: tuple[int, ...]
    planned_batches: tuple[tuple[int, ...], ...] = ()
    planned_batch_specs: tuple[PlannedBatchSpec, ...] = ()
    skipped_revisions: tuple[tuple[int, str], ...] = ()
    approved_hunk_ids: tuple[str, ...] = ()
    excluded_hunk_ids: tuple[str, ...] = ()
    confirmed_logic_risk_bindings: tuple[str, ...] = ()
    preflight_snapshot_fingerprint: str = ''
    approval_bound: bool = False
    approval_fingerprint: str = ''
    task_state: str = 'baseline_ready'
    journal_revision: int = 1
    owner_pid: int = 0
    owner_process_create_time: int = 0
    baseline: BaselineSnapshot | None = None
    update_records: tuple[UpdateIntentRecord, ...] = ()
    batches: tuple[BatchJournalRecord, ...] = ()
    rollback_records: tuple[RollbackJournalRecord, ...] = ()
    manual_takeover_at: str = ''
    manual_takeover_reason: str = ''
    created_at: str = ''
    updated_at: str = ''
    schema_version: int = JOURNAL_SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            'schema_version': int(self.schema_version),
            'task_id': self.task_id,
            'project_id': self.project_id,
            'direction_id': self.direction_id,
            'source_url': redact_svn_url(self.source_url),
            'source_repo_uuid': self.source_repo_uuid,
            'target_url': redact_svn_url(self.target_url),
            'target_wc_path': self.target_wc_path,
            'selected_revisions': [int(r) for r in self.selected_revisions],
            'planned_batches': [[int(r) for r in b] for b in self.planned_batches],
            'planned_batch_specs': [s.to_dict() for s in self.planned_batch_specs],
            'skipped_revisions': [[int(r), str(reason)] for r, reason in self.skipped_revisions],
            'approved_hunk_ids': list(self.approved_hunk_ids),
            'excluded_hunk_ids': list(self.excluded_hunk_ids),
            'confirmed_logic_risk_bindings': list(self.confirmed_logic_risk_bindings),
            'preflight_snapshot_fingerprint': self.preflight_snapshot_fingerprint,
            'approval_bound': bool(self.approval_bound),
            'approval_fingerprint': self.approval_fingerprint,
            'task_state': self.task_state,
            'journal_revision': int(self.journal_revision),
            'owner_pid': int(self.owner_pid),
            'owner_process_create_time': int(self.owner_process_create_time),
            'baseline': self.baseline.to_dict() if self.baseline is not None else None,
            'update_records': [u.to_dict() for u in self.update_records],
            'batches': [b.to_dict() for b in self.batches],
            'rollback_records': [r.to_dict() for r in self.rollback_records],
            'manual_takeover_at': self.manual_takeover_at,
            'manual_takeover_reason': sanitize_journal_summary(self.manual_takeover_reason),
            'created_at': self.created_at,
            'updated_at': self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'MergeTaskJournal':
        if not isinstance(data, dict):
            raise JournalIntegrityError('预写日志顶层结构必须为 JSON 对象。')
        ver = int(data.get('schema_version') or 0)
        if ver != JOURNAL_SCHEMA_VERSION:
            raise JournalIntegrityError(
                f'不支持旧版或未知预写日志格式版本 v{ver}（当前要求 v{JOURNAL_SCHEMA_VERSION} 独立证据格式），'
                '禁止按缺省字段推断自动回滚，请转交人工只读核实现场。'
            )
        task_id = str(data.get('task_id') or '').strip()
        if not task_id:
            raise JournalIntegrityError('预写日志缺少 task_id。')
        raw_base = data.get('baseline')
        raw_planned = data.get('planned_batches') or ()
        planned = tuple(
            tuple(int(r) for r in b)
            for b in raw_planned
            if isinstance(b, (list, tuple)) and b
        )
        return cls(
            schema_version=ver,
            task_id=task_id,
            project_id=str(data.get('project_id') or ''),
            direction_id=str(data.get('direction_id') or ''),
            source_url=str(data.get('source_url') or ''),
            source_repo_uuid=str(data.get('source_repo_uuid') or ''),
            target_url=str(data.get('target_url') or ''),
            target_wc_path=str(data.get('target_wc_path') or ''),
            selected_revisions=tuple(int(r) for r in (data.get('selected_revisions') or ())),
            planned_batches=planned,
            planned_batch_specs=tuple(
                PlannedBatchSpec.from_dict(s) for s in (data.get('planned_batch_specs') or ()) if isinstance(s, dict)
            ),
            skipped_revisions=tuple(
                (int(pair[0]), str(pair[1]))
                for pair in (data.get('skipped_revisions') or ())
                if isinstance(pair, (list, tuple)) and len(pair) >= 2
            ),
            approved_hunk_ids=tuple(str(h) for h in (data.get('approved_hunk_ids') or ())),
            excluded_hunk_ids=tuple(str(h) for h in (data.get('excluded_hunk_ids') or ())),
            confirmed_logic_risk_bindings=tuple(str(k) for k in (data.get('confirmed_logic_risk_bindings') or ())),
            preflight_snapshot_fingerprint=str(data.get('preflight_snapshot_fingerprint') or ''),
            approval_bound=bool(data.get('approval_bound')),
            approval_fingerprint=str(data.get('approval_fingerprint') or ''),
            task_state=str(data.get('task_state') or 'paused'),
            journal_revision=int(data.get('journal_revision') or 1),
            owner_pid=int(data.get('owner_pid') or 0),
            owner_process_create_time=int(data.get('owner_process_create_time') or 0),
            baseline=BaselineSnapshot.from_dict(raw_base) if isinstance(raw_base, dict) else None,
            update_records=tuple(
                UpdateIntentRecord.from_dict(u) for u in (data.get('update_records') or ()) if isinstance(u, dict)
            ),
            batches=tuple(
                BatchJournalRecord.from_dict(b) for b in (data.get('batches') or ()) if isinstance(b, dict)
            ),
            rollback_records=tuple(
                RollbackJournalRecord.from_dict(r) for r in (data.get('rollback_records') or ()) if isinstance(r, dict)
            ),
            manual_takeover_at=str(data.get('manual_takeover_at') or ''),
            manual_takeover_reason=str(data.get('manual_takeover_reason') or ''),
            created_at=str(data.get('created_at') or ''),
            updated_at=str(data.get('updated_at') or ''),
        )


def journal_file_path(task_id: str, *, tasks_dir: str | None = None) -> str:
    base_dir = os.path.abspath(tasks_dir or CODE_MERGE_TASKS_DIR)
    clean_id = str(task_id or '').strip()
    if not clean_id or any(ch in clean_id for ch in ('/', '\\', '..')):
        raise JournalIntegrityError(f'非法任务 ID：{task_id}')
    return os.path.join(base_dir, clean_id, 'merge_journal.json')


def _active_index_path(*, tasks_dir: str | None = None) -> str:
    base_dir = os.path.abspath(tasks_dir or CODE_MERGE_TASKS_DIR)
    return os.path.join(base_dir, 'active_index.json')


def _read_active_index_strict(*, tasks_dir: str | None = None) -> tuple[dict[str, str], str]:
    """严格读取 `active_index.json`；损坏时绝不视为空索引，返回 `(data, error_msg)`。"""
    idx_path = _active_index_path(tasks_dir=tasks_dir)
    if not os.path.exists(idx_path):
        return {}, ''
    try:
        with open(idx_path, 'r', encoding='utf-8') as stream:
            loaded = json.load(stream)
        if not isinstance(loaded, dict):
            return {}, f'活动任务索引文件损坏（非 JSON 对象）：{idx_path}'
        return {str(k): str(v) for k, v in loaded.items()}, ''
    except (OSError, ValueError, TypeError) as exc:
        return {}, f'活动任务索引文件损坏无法解析：{sanitize_journal_summary(str(exc))}'


def _verify_journal_disk_cas(
    journal: MergeTaskJournal,
    *,
    tasks_dir: str | None = None,
    expected_disk_revision: int | None = None,
    allow_new: bool = False,
) -> MergeTaskJournal | None:
    """P1-03：所有写入前核对磁盘最新版本号与终态约束，防止旧窗口内存对象覆盖人工接管/已回滚等新状态。"""
    jpath = journal_file_path(journal.task_id, tasks_dir=tasks_dir)
    if not os.path.exists(jpath):
        if allow_new and int(journal.journal_revision) == 0:
            return None
        raise JournalIntegrityError(f'JOURNAL_MISSING_ON_DISK: 预写日志文件不存在或尚未初始化：{jpath}')
    disk_journal = load_task_journal(journal.task_id, tasks_dir=tasks_dir)
    exp_rev = int(expected_disk_revision) if expected_disk_revision is not None else int(journal.journal_revision)
    if disk_journal.journal_revision != exp_rev:
        raise JournalIntegrityError(
            f'JOURNAL_CONCURRENT_MODIFIED: 任务日志已在磁盘更新（当前 v{disk_journal.journal_revision} / 状态 `{disk_journal.task_state}`，'
            f'请求基于旧版本 v{exp_rev}），已拒绝覆盖写入。'
        )
    if disk_journal.task_state in _TERMINAL_TASK_STATES:
        raise JournalIntegrityError(
            f'JOURNAL_TERMINAL_STATE: 任务 `{disk_journal.task_id}` 已处于终态 `{disk_journal.task_state}`，禁止回写或恢复为 `{journal.task_state}`。'
        )
    return disk_journal


@contextmanager
def _task_journal_write_lock(
    task_id: str,
    *,
    tasks_dir: str | None = None,
    timeout_sec: float = 3.0,
    process_liveness_checker=None,
):
    """P1-B1：按任务 ID 加带持有者身份与存活校验的原子独占锁，防止异常残留死锁并保护 CAS 临界区。"""
    jpath = journal_file_path(task_id, tasks_dir=tasks_dir)
    task_dir = os.path.dirname(os.path.abspath(jpath))
    mutex_path = os.path.join(task_dir, '.journal.write.lock')
    with _exclusive_owner_file_lock(
        mutex_path,
        lock_label=f'任务 `{task_id}` 日志写入锁',
        error_code_prefix='JOURNAL_WRITE_LOCK',
        timeout_sec=timeout_sec,
        process_liveness_checker=process_liveness_checker,
    ):
        yield


@contextmanager
def _active_index_write_lock(
    *,
    tasks_dir: str | None = None,
    timeout_sec: float = 5.0,
    process_liveness_checker=None,
):
    """P1-B2：跨任务共享 `active_index.json` 的独立互斥锁（严格遵循 task_lock -> index_lock 加锁顺序）。"""
    base_dir = os.path.abspath(tasks_dir or CODE_MERGE_TASKS_DIR)
    mutex_path = os.path.join(base_dir, '.active_index.lock')
    with _exclusive_owner_file_lock(
        mutex_path,
        lock_label='活动任务索引写入锁',
        error_code_prefix='ACTIVE_INDEX_LOCK',
        timeout_sec=timeout_sec,
        process_liveness_checker=process_liveness_checker,
    ):
        yield


def save_task_journal(
    journal: MergeTaskJournal,
    *,
    tasks_dir: str | None = None,
    expected_disk_revision: int | None = None,
    _inside_write_lock_hook=None,
) -> MergeTaskJournal:
    """原子持久化预写日志（任务系统锁保护 CAS/终态，共享索引系统锁保护索引预检、日志落盘与索引合并替换）。"""
    with _task_journal_write_lock(journal.task_id, tasks_dir=tasks_dir):
        _verify_journal_disk_cas(
            journal,
            tasks_dir=tasks_dir,
            expected_disk_revision=expected_disk_revision,
            allow_new=(int(journal.journal_revision) == 0),
        )
        if _inside_write_lock_hook is not None:
            _inside_write_lock_hook()

        updated = replace(
            journal,
            journal_revision=max(1, int(journal.journal_revision) + 1),
            updated_at=_utc_now_iso(),
        )
        jpath = journal_file_path(updated.task_id, tasks_dir=tasks_dir)
        wc_key = normalize_wc_key(updated.target_wc_path)

        # P1-B2：保持 task_lock -> index_lock 顺序；把保存前的索引预检也纳入共享索引系统锁内，消除 Windows 锁外读句柄导致的 WinError 5！
        with _active_index_write_lock(tasks_dir=tasks_dir):
            index_data, idx_err = _read_active_index_strict(tasks_dir=tasks_dir)
            if idx_err:
                raise JournalPersistenceError(
                    f'活动任务索引损坏，拒绝覆盖已有映射以防丢失任务记录：{idx_err}'
                )
            _atomic_write_json_strict(jpath, updated.to_dict())
            if index_data.get(wc_key) != updated.task_id:
                index_data[wc_key] = updated.task_id
                idx_path = _active_index_path(tasks_dir=tasks_dir)
                _atomic_write_json_strict(idx_path, index_data)
        return updated


def load_task_journal(task_id: str, *, tasks_dir: str | None = None) -> MergeTaskJournal:
    """严格加载指定任务预写日志；文件缺失或损坏时抛出 JournalIntegrityError。"""
    jpath = journal_file_path(task_id, tasks_dir=tasks_dir)
    if not os.path.exists(jpath):
        raise JournalIntegrityError(f'预写日志文件不存在：{jpath}')
    try:
        with open(jpath, 'r', encoding='utf-8') as stream:
            raw = json.load(stream)
    except (OSError, ValueError, TypeError) as exc:
        raise JournalIntegrityError(f'预写日志损坏无法解析：{sanitize_journal_summary(str(exc))}') from exc
    return MergeTaskJournal.from_dict(raw)


def find_latest_task_id_for_wc(wc_path: str, *, tasks_dir: str | None = None) -> tuple[str, str]:
    """根据目标工作副本真实路径查找最近一次外部任务 ID；返回 `(task_id, index_error)`。

    - 若 `active_index.json` 存在则在共享索引系统锁内严格读取（防止 Windows 读句柄冲突），损坏仍 fail-closed；
    - 若索引正常（或缺失）却未收录该工作副本，兜底扫描 `tasks_dir` 下已落盘的 `merge_journal.json`，避免已保存任务被误报为无任务。
    """
    base_dir = os.path.abspath(tasks_dir or CODE_MERGE_TASKS_DIR)
    idx_path = _active_index_path(tasks_dir=tasks_dir)
    wc_key = normalize_wc_key(wc_path)
    if os.path.exists(idx_path):
        try:
            with _active_index_write_lock(tasks_dir=tasks_dir):
                index_data, idx_err = _read_active_index_strict(tasks_dir=tasks_dir)
        except JournalIntegrityError as exc:
            return '', f'活动任务索引正被并发写入占用，请稍后刷新重试：{sanitize_journal_summary(str(exc))}'
        except JournalPersistenceError:
            index_data, idx_err = _read_active_index_strict(tasks_dir=tasks_dir)
        if idx_err:
            return '', idx_err
        mapped = str(index_data.get(wc_key) or '').strip()
        if mapped:
            return mapped, ''
    if not os.path.isdir(base_dir):
        return '', ''
    return _scan_latest_task_id_for_wc(wc_key, tasks_dir=base_dir), ''


def create_clean_baseline_snapshot(
    wc_path: str,
    *,
    wc_snapshot: SvnWorkingCopySnapshot | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> BaselineSnapshot:
    """仅在核实干净、完整、无混合修订、无冲突的工作副本上建立合并恢复基准。"""
    abs_wc = os.path.realpath(os.path.abspath(str(wc_path or '').strip()))
    snap = wc_snapshot or get_working_copy_snapshot(abs_wc, check_remote=False, cancel_token=cancel_token)

    problems: list[str] = []
    if snap.has_local_changes:
        problems.append('存在未提交的本地修改或属性变更')
    if snap.has_conflicts:
        problems.append('存在未解决的 SVN 冲突')
    if snap.has_mixed_revisions:
        problems.append(f'存在混合工作副本修订号 {snap.distinct_revisions}')
    if snap.has_incomplete:
        problems.append('工作副本检出不完整或存在稀疏/排除目录')
    if snap.has_switched:
        problems.append('工作副本存在已切换（switched）子目录')
    if snap.has_externals:
        problems.append('工作副本存在外部引用（externals）')
    if not snap.is_wc_root:
        problems.append('目标目录不是 SVN 工作副本根目录')
    if problems:
        raise JournalIntegrityError(f'无法建立合并恢复基准（目标工作副本不干净或不完整）：{"；".join(problems)}')

    props_map = capture_wc_all_props_sha256(abs_wc, cancel_token=cancel_token)
    unversioned = tuple(sorted({
        _normalize_rel_path(e.path)
        for e in snap.entries
        if e.wc_item == 'unversioned' and _normalize_rel_path(e.path)
    }))
    return BaselineSnapshot(
        wc_path=abs_wc,
        target_url=snap.info.url,
        repo_uuid=snap.info.repo_uuid,
        repo_root_url=snap.info.repo_root,
        wc_revision=int(snap.info.revision),
        captured_at=_utc_now_iso(),
        tracked_props_sha256=props_map,
        unversioned_paths_at_start=unversioned,
    )


def compute_journal_approval_fingerprint(
    *,
    project_id: str,
    direction_id: str,
    source_url: str,
    target_url: str,
    repo_uuid: str,
    wc_path: str,
    baseline_rev: int,
    preflight_snapshot_fingerprint: str,
    selected_revisions: tuple[int, ...],
    planned_batches: tuple[tuple[int, ...], ...],
    planned_batch_specs: tuple[PlannedBatchSpec, ...],
    skipped_revisions: tuple[tuple[int, str], ...] = (),
    approved_hunk_ids: tuple[str, ...],
    excluded_hunk_ids: tuple[str, ...],
    confirmed_logic_risk_bindings: tuple[str, ...] = (),
) -> str:
    """基于审批后的完整合并范围与批次约束计算可复算审批指纹（供建账写入与每批登记前重新核验）。"""
    fp_payload = {
        'project_id': str(project_id or ''),
        'direction_id': str(direction_id or ''),
        'source_url': canonical_svn_url(source_url),
        'target_url': canonical_svn_url(target_url),
        'repo_uuid': str(repo_uuid or ''),
        'wc_key': normalize_wc_key(wc_path),
        'baseline_rev': int(baseline_rev),
        'preflight_snapshot_fingerprint': str(preflight_snapshot_fingerprint or ''),
        'selected_revisions': [int(r) for r in selected_revisions],
        'planned_batches': [[int(r) for r in b] for b in planned_batches],
        'planned_batch_specs': [s.to_dict() for s in planned_batch_specs],
        'skipped_revisions': [[int(r), str(reason)] for r, reason in skipped_revisions],
        'approved_hunk_ids': sorted(str(h) for h in approved_hunk_ids),
        'excluded_hunk_ids': sorted(str(h) for h in excluded_hunk_ids),
        'confirmed_logic_risk_bindings': sorted(str(k) for k in confirmed_logic_risk_bindings),
    }
    return compute_bytes_sha256(json.dumps(fp_payload, sort_keys=True, separators=(',', ':')).encode('utf-8'))


def _validate_stage1_stage2_binding(
    *,
    preflight_report: Stage1PreflightReport,
    stage2_report: Stage2AnalysisReport,
    baseline: BaselineSnapshot,
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[tuple[int, ...], ...],
    tuple[PlannedBatchSpec, ...],
    tuple[tuple[int, str], ...],
    str,
    str,
]:
    """逐项校验 Stage 1 预检报告、Stage 2 深度核查报告（含输入基线快照）与当前干净基线的完整一致性。"""
    if not preflight_report.passed or not preflight_report.verified_revisions:
        raise JournalIntegrityError('Stage 1 预检未通过或缺少已核实修订号，禁止绑定合并执行审批。')
    if stage2_report is None or not isinstance(stage2_report, Stage2AnalysisReport):
        raise JournalIntegrityError('创建合并执行预写日志必须绑定已通过的 Stage 2 深度核查报告（禁止省略）。')
    if not stage2_report.ready_for_execution_plan:
        raise JournalIntegrityError(
            f'Stage 2 核查尚未放行（verdict={stage2_report.verdict_status}），禁止绑定合并执行审批。'
        )
    if stage2_report.project_id != preflight_report.project_id:
        raise JournalIntegrityError('Stage 2 报告与 Stage 1 预检的项目 ID 不一致（禁止串用报告）。')
    if stage2_report.direction_id != preflight_report.direction_id:
        raise JournalIntegrityError('Stage 2 报告与 Stage 1 预检的合并方向不一致（禁止串用报告）。')
    if canonical_svn_url(stage2_report.source_url) != canonical_svn_url(preflight_report.source_url):
        raise JournalIntegrityError('Stage 2 报告与 Stage 1 预检的源分支地址不一致（禁止串用报告）。')
    if canonical_svn_url(stage2_report.target_url) != canonical_svn_url(preflight_report.target_url):
        raise JournalIntegrityError('Stage 2 报告与 Stage 1 预检的目标分支地址不一致（禁止串用报告）。')
    if normalize_wc_key(stage2_report.target_wc_path) != normalize_wc_key(preflight_report.target_wc_path):
        raise JournalIntegrityError('Stage 2 报告与 Stage 1 预检的目标工作副本目录不一致（禁止串用报告）。')
    if normalize_wc_key(baseline.wc_path) != normalize_wc_key(preflight_report.target_wc_path):
        raise JournalIntegrityError('目标工作副本真实目录与预检报告不一致。')
    if tuple(stage2_report.selected_revisions) != tuple(preflight_report.verified_revisions):
        raise JournalIntegrityError('Stage 2 报告与 Stage 1 预检的手动选版集合不一致（禁止串用报告）。')

    expected_pf_fp = compute_preflight_snapshot_fingerprint(preflight_report)
    if preflight_report.target_wc_snapshot is not None:
        pf_info = preflight_report.target_wc_snapshot.info
        if baseline.repo_uuid != pf_info.repo_uuid or canonical_svn_url(baseline.target_url) != canonical_svn_url(pf_info.url):
            raise JournalIntegrityError('目标工作副本仓库标识或分支地址与预检快照不一致，禁止建账。')
        if baseline.wc_revision != int(pf_info.revision):
            raise JournalIntegrityError(
                f'目标工作副本当前基线版本 r{baseline.wc_revision} 与预检快照版本 r{pf_info.revision} 不一致，请重新预检。'
            )

    # P1-01：强绑定 Stage 2 报告所基于的输入目标基线版本与预检快照指纹（更新后严禁复用更新前的旧 Stage 2 报告！）
    if int(stage2_report.target_wc_revision or 0) <= 0:
        raise JournalIntegrityError('Stage 2 报告缺少输入目标工作副本基线版本号，禁止绑定合并审批。')
    if int(stage2_report.target_wc_revision) != baseline.wc_revision:
        raise JournalIntegrityError(
            f'Stage 2 报告基于旧目标基线 r{stage2_report.target_wc_revision}，与当前工作副本基线 r{baseline.wc_revision} 不一致，禁止复用旧报告。'
        )
    if stage2_report.target_repo_uuid and stage2_report.target_repo_uuid != baseline.repo_uuid:
        raise JournalIntegrityError('Stage 2 报告目标仓库 UUID 与当前工作副本不一致，禁止复用。')
    if not stage2_report.preflight_snapshot_fingerprint or stage2_report.preflight_snapshot_fingerprint != expected_pf_fp:
        raise JournalIntegrityError('Stage 2 报告的输入预检快照指纹与当前 Stage 1 预检快照不一致，禁止跨快照复用。')

    sa_by_rev = {int(sa.revision): sa for sa in stage2_report.split_assessments}
    hf_by_rev = {int(hf.revision): hf for hf in stage2_report.history_findings}
    cfg_by_rev: dict[int, list] = {}
    for dec in stage2_report.config_decisions:
        cfg_by_rev.setdefault(int(dec.revision), []).append(dec)

    approved_ids: list[str] = []
    excluded_ids: list[str] = []
    skipped_revs: list[tuple[int, str]] = []
    # per_rev_plan: rev -> (action_kind, allowed_modes, is_partial, app_paths, exc_paths, split_paths, app_hunks, exc_hunks)
    # action_kind: 'skip' | 'single' | 'native_groupable'
    per_rev_plan: dict[
        int,
        tuple[str, tuple[str, ...], bool, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]],
    ] = {}

    for rev in preflight_report.verified_revisions:
        rev_i = int(rev)
        sa = sa_by_rev.get(rev_i)
        hf = hf_by_rev.get(rev_i)
        r_cfgs = cfg_by_rev.get(rev_i, [])

        # P1-A：严格利用 Stage 2 历史核查结论，拒绝未决核验态、跳过已合入或全排除版本、独立隔离部分已存在与回退重合版本！
        if hf is not None and hf.status in ('needs_verification', 'history_incomplete'):
            raise JournalIntegrityError(
                f'r{rev_i} 历史核查状态为 `{hf.status}`（尚未核清），禁止生成写入执行计划。'
            )
        if hf is not None and hf.status == 'already_in_target':
            skipped_revs.append((rev_i, 'already_in_target'))
            per_rev_plan[rev_i] = ('skip', (), False, (), (), (), (), ())
            continue

        r_app_hunks_raw = tuple(sorted(set(sa.approved_hunk_ids))) if sa is not None else ()
        r_exc_hunks = tuple(sorted(set(sa.excluded_hunk_ids))) if sa is not None else ()
        kept_or_deferred_cfg = {
            _normalize_rel_path(d.relative_path) for d in r_cfgs if d.action in ('keep_target', 'defer')
        }
        has_partial_cfg = any(d.action in ('keep_target', 'merge_selected_hunks', 'defer') for d in r_cfgs)

        exc_set = set(r_exc_hunks)
        present_hunk_set = set(hf.present_hunk_ids) if hf is not None else set()
        missing_hunk_set = set(hf.missing_hunk_ids) if hf is not None else set()
        is_partially_in_target = bool(hf is not None and hf.status == 'partially_in_target')
        is_reverted_confirmed = bool(hf is not None and hf.status == 'reverted_confirmed')
        is_conflict_possible = bool(hf is not None and hf.status == 'not_merged_conflict_possible')

        # P1-A1：部分已存在或已确认回退版本若仍带有未核实或无法精确匹配的差异，必须暂停禁止生成写入计划！
        if is_partially_in_target or is_reverted_confirmed:
            if hf.unverifiable_items or hf.diverged_hunk_ids:
                raise JournalIntegrityError(
                    f'r{rev_i} 存在未核实或无法精确确认的差异'
                    f'（unverifiable={len(hf.unverifiable_items)}, diverged={len(hf.diverged_hunk_ids)}），'
                    '禁止生成写入执行计划。'
                )

        # Stage 3B S3B-1：纯净未合入分叉修订严禁混入拆块或配置排除，且每个分叉块须有 NATIVE_MERGE_CONFLICT_POSSIBLE 确认绑定
        if is_conflict_possible:
            if (sa is not None and (sa.is_partial or r_exc_hunks)) or has_partial_cfg:
                raise JournalIntegrityError(
                    f'r{rev_i} 为上下文分叉待三方合并修订，禁止与拆块/配置排除混用，请取消局部排除或转人工合并。'
                )
            confirmed_ncp_hids = {
                it.risk_hunk_id
                for it in stage2_report.blocking_issues
                if (
                    it.code == 'NATIVE_MERGE_CONFLICT_POSSIBLE'
                    and it.confirmable
                    and it.confirmation_id in set(stage2_report.confirmed_logic_risk_ids)
                )
            }
            missing_ncp = sorted(set(hf.diverged_hunk_ids) - confirmed_ncp_hids)
            if missing_ncp:
                raise JournalIntegrityError(
                    f'r{rev_i} 存在未确认的上下文分叉差异块（{missing_ncp[:5]}），禁止生成写入执行计划。'
                )

        # P1-A1：对所有历史状态先按块排除已存在（present）与明确排除（excluded）的差异块；
        # 部分已存在与已确认回退版本仅纳入当前仍缺失（missing）且已批准的有效块，绝不把已保留功能带回执行范围！
        if is_partially_in_target or is_reverted_confirmed:
            allowed_missing = missing_hunk_set - exc_set - present_hunk_set
            effective_hunk_set = (set(r_app_hunks_raw) & allowed_missing) if r_app_hunks_raw else allowed_missing
        else:
            effective_hunk_set = set(r_app_hunks_raw) - exc_set - present_hunk_set

        # 若全部差异块被排除、已存在或全部配置被保留/暂缓导致无有效待执行项 -> 跳过不建写入批次！
        is_partial_user = bool(sa is not None and (sa.is_partial or r_exc_hunks)) or has_partial_cfg
        has_history_omission = bool(present_hunk_set) or bool(r_app_hunks_raw and (set(r_app_hunks_raw) - effective_hunk_set))
        is_partial_r = is_partial_user or is_partially_in_target or has_history_omission

        r_app_paths: set[str] = set()
        r_exc_paths: set[str] = set()
        r_same_file_splits: set[str] = set()
        r_effective_hunks: set[str] = set()
        if sa is not None:
            for fp in sa.files:
                rel_fp = _normalize_rel_path(fp.relative_path)
                if not rel_fp:
                    continue
                if rel_fp in kept_or_deferred_cfg:
                    r_exc_paths.add(rel_fp)
                    continue
                f_hids = {h.hunk_id for h in fp.hunks}
                if f_hids:
                    eff_in_file = f_hids & effective_hunk_set
                    omitted_in_file = f_hids - eff_in_file
                    if eff_in_file:
                        r_app_paths.add(rel_fp)
                        r_effective_hunks.update(eff_in_file)
                        if omitted_in_file and (omitted_in_file & (exc_set | present_hunk_set)):
                            r_same_file_splits.add(rel_fp)
                    elif omitted_in_file:
                        r_exc_paths.add(rel_fp)
                else:
                    if not is_partial_r:
                        r_app_paths.add(rel_fp)

        if sa is not None and not r_app_paths and not r_effective_hunks:
            skip_reason = (
                'already_in_target'
                if (is_partially_in_target or (is_reverted_confirmed and present_hunk_set and not kept_or_deferred_cfg))
                else 'all_hunks_excluded'
            )
            skipped_revs.append((rev_i, skip_reason))
            excluded_ids.extend(r_exc_hunks)
            per_rev_plan[rev_i] = ('skip', (), False, (), tuple(sorted(r_exc_paths)), (), (), r_exc_hunks)
            continue

        eff_hunks_tuple = tuple(sorted(r_effective_hunks if sa is not None else effective_hunk_set))
        approved_ids.extend(eff_hunks_tuple)
        excluded_ids.extend(r_exc_hunks)

        if is_conflict_possible:
            # Stage 3B S3B-1：强制拆分为独立单修订 native_merge 批次（严禁合并入区间批次，严禁改走 partial_hunk_apply）
            per_rev_plan[rev_i] = (
                'single',
                ('native_merge',),
                False,
                tuple(sorted(r_app_paths)),
                tuple(sorted(r_exc_paths)),
                (),
                eff_hunks_tuple,
                (),
            )
        elif is_partial_r:
            per_rev_plan[rev_i] = (
                'single',
                ('partial_hunk_apply',),
                True,
                tuple(sorted(r_app_paths)),
                tuple(sorted(r_exc_paths)),
                tuple(sorted(r_same_file_splits)),
                eff_hunks_tuple,
                r_exc_hunks,
            )
        elif is_reverted_confirmed:
            per_rev_plan[rev_i] = (
                'single',
                ('native_merge', 'partial_hunk_apply'),
                False,
                tuple(sorted(r_app_paths)),
                tuple(sorted(r_exc_paths)),
                tuple(sorted(r_same_file_splits)),
                eff_hunks_tuple,
                r_exc_hunks,
            )
        else:
            per_rev_plan[rev_i] = (
                'native_groupable',
                ('native_merge', 'partial_hunk_apply'),
                False,
                tuple(sorted(r_app_paths)),
                tuple(sorted(r_exc_paths)),
                tuple(sorted(r_same_file_splits)),
                eff_hunks_tuple,
                r_exc_hunks,
            )

    raw_batches = tuple(
        tuple(int(r) for r in b)
        for b in preflight_report.execution_batches
        if b
    ) or tuple((int(r),) for r in preflight_report.verified_revisions)

    # P1-A：按实际待执行动作切分连续批次——已跳过、部分已存在、部分拆分或回退重合版本均切断连续原生区间，绝不跨版合并！
    specs: list[PlannedBatchSpec] = []
    for batch_revs in raw_batches:
        run_native: list[int] = []

        def _flush_native() -> None:
            if not run_native:
                return
            b_revs = tuple(run_native)
            b_app_p: set[str] = set()
            b_exc_p: set[str] = set()
            b_split_p: set[str] = set()
            b_app_h: set[str] = set()
            b_exc_h: set[str] = set()
            for r_n in b_revs:
                _, _, _, app_p, exc_p, spl_p, app_h, exc_h = per_rev_plan[r_n]
                b_app_p.update(app_p)
                b_exc_p.update(exc_p)
                b_split_p.update(spl_p)
                b_app_h.update(app_h)
                b_exc_h.update(exc_h)
            specs.append(PlannedBatchSpec(
                revisions=b_revs,
                allowed_modes=('native_merge', 'partial_hunk_apply'),
                requires_partial_hunk_apply=False,
                approved_paths=tuple(sorted(b_app_p)),
                excluded_paths=tuple(sorted(b_exc_p - b_app_p)),
                same_file_split_paths=tuple(sorted(b_split_p)),
                source_peg_rev=b_revs[-1],
                approved_hunk_ids=tuple(sorted(b_app_h)),
                excluded_hunk_ids=tuple(sorted(b_exc_h)),
            ))
            run_native.clear()

        for r in batch_revs:
            kind, modes, is_p, app_p, exc_p, spl_p, app_h, exc_h = per_rev_plan.get(
                r, ('native_groupable', ('native_merge', 'partial_hunk_apply'), False, (), (), (), (), ())
            )
            if kind == 'skip':
                _flush_native()
                continue
            if kind == 'single':
                _flush_native()
                specs.append(PlannedBatchSpec(
                    revisions=(r,),
                    allowed_modes=modes,
                    requires_partial_hunk_apply=is_p,
                    approved_paths=app_p,
                    excluded_paths=exc_p,
                    same_file_split_paths=spl_p,
                    source_peg_rev=r,
                    approved_hunk_ids=app_h,
                    excluded_hunk_ids=exc_h,
                ))
            else:
                run_native.append(r)
        _flush_native()

    planned_specs = tuple(specs)
    planned_batches = tuple(s.revisions for s in planned_specs)
    skipped_tuple = tuple(skipped_revs)

    # Stage 3B：校验所有 LOGIC_* 风险——扫描截断严禁建账；可确认风险必须同时具备完整无明文哈希绑定键
    binding_map: dict[str, tuple[str, str, str, str]] = {}
    for b_tup in stage2_report.confirmed_logic_risk_bindings:
        if len(b_tup) != 4:
            continue
        recomputed = compute_logic_risk_confirmation_id(
            hunk_id=b_tup[0],
            issue_code=b_tup[1],
            target_snapshot_sha256=b_tup[2],
            source_diff_fingerprint=b_tup[3],
        )
        binding_map[recomputed] = (str(b_tup[0]), str(b_tup[1]), str(b_tup[2]), str(b_tup[3]))
    confirmed_logic_set = set(stage2_report.confirmed_logic_risk_ids)
    logic_risk_keys: list[str] = []
    for issue in stage2_report.blocking_issues:
        if issue.code in NON_CONFIRMABLE_LOGIC_RISK_CODES:
            raise JournalIntegrityError(
                f'LOGIC_SCOPE_SCAN_INCOMPLETE 禁止人工勾选放行，请转 IDEA 或 TortoiseSVN 人工合并：{issue.message}'
            )
        if not (issue.confirmable and issue.code in CONFIRMABLE_LOGIC_RISK_CODES and issue.confirmation_id):
            raise JournalIntegrityError(f'存在不可勾选的阻塞风险项 `{issue.code}`，禁止建账。')
        if issue.confirmation_id not in confirmed_logic_set or issue.confirmation_id not in binding_map:
            raise JournalIntegrityError(
                f'LOGIC_* 风险 `{issue.code}` 缺少有效的当前快照人工确认绑定键，禁止建账。'
            )
        exp_cid = compute_logic_risk_confirmation_id(
            hunk_id=issue.risk_hunk_id,
            issue_code=issue.code,
            target_snapshot_sha256=issue.target_snapshot_sha256,
            source_diff_fingerprint=issue.source_diff_fingerprint,
        )
        if exp_cid != issue.confirmation_id or binding_map[issue.confirmation_id] != (
            issue.risk_hunk_id,
            issue.code,
            issue.target_snapshot_sha256,
            issue.source_diff_fingerprint,
        ):
            raise JournalIntegrityError(
                f'LOGIC_* 风险 `{issue.code}` 的绑定哈希核验失败（可能已篡改或快照漂移），禁止建账。'
            )
        logic_risk_keys.append(f'{issue.code}:{issue.confirmation_id}')
    confirmed_logic_keys_tuple = tuple(sorted(set(logic_risk_keys)))

    fp = compute_journal_approval_fingerprint(
        project_id=preflight_report.project_id,
        direction_id=preflight_report.direction_id,
        source_url=preflight_report.source_url,
        target_url=baseline.target_url,
        repo_uuid=baseline.repo_uuid,
        wc_path=baseline.wc_path,
        baseline_rev=baseline.wc_revision,
        preflight_snapshot_fingerprint=expected_pf_fp,
        selected_revisions=tuple(preflight_report.verified_revisions),
        planned_batches=planned_batches,
        planned_batch_specs=planned_specs,
        skipped_revisions=skipped_tuple,
        approved_hunk_ids=tuple(approved_ids),
        excluded_hunk_ids=tuple(excluded_ids),
        confirmed_logic_risk_bindings=confirmed_logic_keys_tuple,
    )
    return tuple(approved_ids), tuple(excluded_ids), planned_batches, planned_specs, skipped_tuple, expected_pf_fp, fp, confirmed_logic_keys_tuple


def create_update_only_task_journal(
    *,
    preflight_report: Stage1PreflightReport,
    task_id: str = '',
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """创建仅含更新意图的预写日志（尚未绑定 Stage 2 合并审批，禁止登记任何合并批次直至更新后重新预检并绑定）。"""
    if not preflight_report.target_wc_path or not preflight_report.target_url:
        raise JournalIntegrityError('预检报告缺少目标工作副本或目标地址，无法创建更新任务日志。')
    baseline = create_clean_baseline_snapshot(
        preflight_report.target_wc_path,
        cancel_token=cancel_token,
    )
    if preflight_report.target_wc_snapshot is not None:
        pf_info = preflight_report.target_wc_snapshot.info
        if baseline.repo_uuid != pf_info.repo_uuid or canonical_svn_url(baseline.target_url) != canonical_svn_url(pf_info.url):
            raise JournalIntegrityError('目标工作副本身份与预检快照不一致，禁止创建更新日志。')

    now = _utc_now_iso()
    cur_pid = os.getpid()
    journal = MergeTaskJournal(
        task_id=str(task_id or '').strip() or f'merge-{uuid.uuid4().hex[:12]}',
        project_id=preflight_report.project_id,
        direction_id=preflight_report.direction_id,
        source_url=redact_svn_url(preflight_report.source_url),
        source_repo_uuid=preflight_report.source_info.repo_uuid if preflight_report.source_info else baseline.repo_uuid,
        target_url=redact_svn_url(baseline.target_url),
        target_wc_path=baseline.wc_path,
        selected_revisions=tuple(preflight_report.verified_revisions or preflight_report.selected_revisions),
        planned_batches=(),
        approval_bound=False,
        approval_fingerprint='',
        task_state='update_only',
        journal_revision=0,
        owner_pid=cur_pid,
        owner_process_create_time=get_process_create_time(cur_pid),
        baseline=baseline,
        created_at=now,
        updated_at=now,
    )
    return save_task_journal(journal, tasks_dir=tasks_dir)


def create_task_journal_from_stage2(
    *,
    preflight_report: Stage1PreflightReport,
    stage2_report: Stage2AnalysisReport,
    task_id: str = '',
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """基于已通过且逐项一致的 Stage 1 + Stage 2 报告与干净工作副本创建并持久化初始预写日志。"""
    baseline = create_clean_baseline_snapshot(
        preflight_report.target_wc_path,
        cancel_token=cancel_token,
    )
    approved_ids, excluded_ids, planned_batches, planned_specs, skipped_revs, pf_snap_fp, approval_fp, logic_risk_keys = _validate_stage1_stage2_binding(
        preflight_report=preflight_report,
        stage2_report=stage2_report,
        baseline=baseline,
    )

    now = _utc_now_iso()
    cur_pid = os.getpid()
    journal = MergeTaskJournal(
        task_id=str(task_id or '').strip() or f'merge-{uuid.uuid4().hex[:12]}',
        project_id=preflight_report.project_id,
        direction_id=preflight_report.direction_id,
        source_url=redact_svn_url(preflight_report.source_url),
        source_repo_uuid=preflight_report.source_info.repo_uuid if preflight_report.source_info else baseline.repo_uuid,
        target_url=redact_svn_url(baseline.target_url),
        target_wc_path=baseline.wc_path,
        selected_revisions=tuple(preflight_report.verified_revisions),
        planned_batches=planned_batches,
        planned_batch_specs=planned_specs,
        skipped_revisions=skipped_revs,
        approved_hunk_ids=approved_ids,
        excluded_hunk_ids=excluded_ids,
        confirmed_logic_risk_bindings=logic_risk_keys,
        preflight_snapshot_fingerprint=pf_snap_fp,
        approval_bound=True,
        approval_fingerprint=approval_fp,
        task_state='baseline_ready',
        journal_revision=0,
        owner_pid=cur_pid,
        owner_process_create_time=get_process_create_time(cur_pid),
        baseline=baseline,
        created_at=now,
        updated_at=now,
    )
    return save_task_journal(journal, tasks_dir=tasks_dir)


def bind_stage2_approval_to_journal(
    journal: MergeTaskJournal,
    *,
    preflight_report: Stage1PreflightReport,
    stage2_report: Stage2AnalysisReport,
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """在更新完成并重新预检后，将最新通过的 Stage 1 + Stage 2 审批绑定到现有任务日志。"""
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    if journal.batches:
        raise JournalIntegrityError('任务已产生合并批次记录，禁止重新绑定审批范围，请新建任务。')
    if journal.task_state in _TERMINAL_TASK_STATES:
        raise JournalIntegrityError(f'任务当前状态为 {journal.task_state}，禁止重新绑定审批。')
    if any(u.status in ('intent_logged', 'interrupted') for u in journal.update_records):
        raise JournalIntegrityError('存在未决的更新意图记录，禁止绑定合并审批。')

    baseline = create_clean_baseline_snapshot(journal.target_wc_path, cancel_token=cancel_token)
    approved_ids, excluded_ids, planned_batches, planned_specs, skipped_revs, pf_snap_fp, approval_fp = _validate_stage1_stage2_binding(
        preflight_report=preflight_report,
        stage2_report=stage2_report,
        baseline=baseline,
    )
    updated = replace(
        journal,
        source_url=redact_svn_url(preflight_report.source_url),
        source_repo_uuid=preflight_report.source_info.repo_uuid if preflight_report.source_info else baseline.repo_uuid,
        selected_revisions=tuple(preflight_report.verified_revisions),
        planned_batches=planned_batches,
        planned_batch_specs=planned_specs,
        skipped_revisions=skipped_revs,
        approved_hunk_ids=approved_ids,
        excluded_hunk_ids=excluded_ids,
        preflight_snapshot_fingerprint=pf_snap_fp,
        approval_bound=True,
        approval_fingerprint=approval_fp,
        task_state='baseline_ready',
        baseline=baseline,
    )
    return save_task_journal(updated, tasks_dir=tasks_dir)


def record_update_intent(
    journal: MergeTaskJournal,
    *,
    confirmed_target_revision: int,
    pre_wc_revision: int | None = None,
    tasks_dir: str | None = None,
) -> tuple[MergeTaskJournal, UpdateIntentRecord]:
    """写前登记确认更新意图（与合并批次严格隔离，且更新开始后立即作废旧审批）。"""
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    if journal.batches:
        raise JournalIntegrityError('已开始合并批次后禁止追加预合并更新意图，请先核实或回滚。')
    if journal.task_state in _TERMINAL_TASK_STATES:
        raise JournalIntegrityError(f'任务已处于终态 {journal.task_state}，禁止登记更新意图。')
    if any(u.status in ('intent_logged', 'interrupted') for u in journal.update_records):
        raise JournalIntegrityError('存在尚未落账的更新意图，禁止重复登记更新。')
    if int(confirmed_target_revision) <= 0:
        raise JournalIntegrityError(f'非法目标更新修订号：{confirmed_target_revision}')

    pre_rev = pre_wc_revision if pre_wc_revision is not None else (
        journal.baseline.wc_revision if journal.baseline is not None else 0
    )
    rec = UpdateIntentRecord(
        update_id=f'upd-{uuid.uuid4().hex[:8]}',
        pre_wc_revision=int(pre_rev),
        confirmed_target_revision=int(confirmed_target_revision),
        status='intent_logged',
        recorded_at=_utc_now_iso(),
    )
    updated = replace(
        journal,
        task_state='updating',
        planned_batches=(),
        planned_batch_specs=(),
        skipped_revisions=(),
        preflight_snapshot_fingerprint='',
        approval_bound=False,
        approval_fingerprint='',
        update_records=(*journal.update_records, rec),
    )
    saved = save_task_journal(updated, tasks_dir=tasks_dir)
    return saved, rec


def finalize_update_and_refresh_baseline(
    journal: MergeTaskJournal,
    *,
    update_id: str,
    succeeded: bool,
    error_code: str = '',
    error_summary: str = '',
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """更新完成后核实目标身份、干净状态与精确确认修订号，刷新恢复基准并强制旧审批失效（须重新预检）。"""
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    target_rec = next((u for u in journal.update_records if u.update_id == update_id), None)
    if target_rec is None:
        raise JournalIntegrityError(f'未找到对应的更新意图记录：{update_id}')

    new_baseline = journal.baseline
    post_rev: int | None = None
    final_status = 'completed' if succeeded else 'failed'
    err_code = error_code
    err_msg = error_summary
    mismatch_exc: JournalIntegrityError | None = None

    if succeeded:
        candidate_base = create_clean_baseline_snapshot(journal.target_wc_path, cancel_token=cancel_token)
        post_rev = candidate_base.wc_revision
        if journal.baseline is not None:
            if candidate_base.repo_uuid != journal.baseline.repo_uuid or (
                canonical_svn_url(candidate_base.target_url) != canonical_svn_url(journal.baseline.target_url)
            ):
                final_status = 'failed'
                err_code = 'UPDATE_TARGET_IDENTITY_MISMATCH'
                err_msg = '更新后目标工作副本仓库标识或分支地址发生变化，已中止刷新基准。'
                mismatch_exc = JournalIntegrityError(err_msg)
        if mismatch_exc is None and candidate_base.wc_revision != target_rec.confirmed_target_revision:
            final_status = 'failed'
            err_code = 'UPDATE_REVISION_MISMATCH'
            err_msg = (
                f'更新后工作副本实际修订号为 r{candidate_base.wc_revision}，'
                f'与用户确认的 r{target_rec.confirmed_target_revision} 不一致，禁止继续合并。'
            )
            mismatch_exc = JournalIntegrityError(err_msg)
        if mismatch_exc is None:
            new_baseline = candidate_base

    new_records = tuple(
        replace(
            rec,
            status=final_status,
            completed_at=_utc_now_iso(),
            post_wc_revision=post_rev,
            error_code=err_code,
            error_summary=sanitize_journal_summary(err_msg),
        )
        if rec.update_id == update_id
        else rec
        for rec in journal.update_records
    )

    # 无论更新成功与否，旧审批均保持失效（更新成功后须重新执行 Stage 1/2 预检并绑定后才允许合并写入）
    updated = replace(
        journal,
        task_state='recheck_required' if final_status == 'completed' else 'paused',
        approval_bound=False,
        approval_fingerprint='',
        baseline=new_baseline,
        update_records=new_records,
    )
    saved = save_task_journal(updated, tasks_dir=tasks_dir)
    if mismatch_exc is not None:
        raise mismatch_exc
    return saved


def _expected_pre_batch_state_map(journal: MergeTaskJournal) -> dict[str, PathStateSnapshot]:
    """汇总前面所有已完成批次核实后的路径状态，用于检验本批写前连续性（识别批次间外部修改、手工还原或提前提交）。"""
    state_map: dict[str, PathStateSnapshot] = {}
    for b in journal.batches:
        if not is_batch_verified_completed(b):
            continue
        for p in b.actual_changed_paths:
            snap = b.post_batch_snapshots.get(p)
            if snap is not None:
                state_map[p] = snap
    return state_map


def _verify_pre_batch_continuity(
    journal: MergeTaskJournal,
    wc_snap: SvnWorkingCopySnapshot,
    props_map: dict[str, dict[str, str]],
    *,
    cancel_token: SvnCancelToken | None = None,
) -> None:
    """P1-02：核实当前工作副本与干净基准及所有前序已完成批次结果完全连续（覆盖手工还原变干净、提前单文件提交与整体切版）。"""
    assert journal.baseline is not None
    expected_map = _expected_pre_batch_state_map(journal)
    baseline_unv = set(journal.baseline.unversioned_paths_at_start)
    created_unv_prev: dict[str, str] = {}
    for b in journal.batches:
        if b.status == 'completed':
            created_unv_prev.update(b.created_unversioned_paths)

    drifts: list[str] = []

    # 1) 工作副本整体基线版本与结构健康核查（阻止外部 `svn update` 干净副本、混合修订、稀疏或切换）
    if int(wc_snap.info.revision) != int(journal.baseline.wc_revision):
        drifts.append(
            f'<工作副本根目录>(工作副本基线版本由 r{journal.baseline.wc_revision} 变为 r{wc_snap.info.revision}，疑似外部更新或提交)'
        )
    if wc_snap.has_mixed_revisions:
        drifts.append(f'<工作副本>(出现混合修订号 {wc_snap.distinct_revisions})')
    if wc_snap.has_incomplete or wc_snap.has_switched or wc_snap.has_externals:
        drifts.append('<工作副本>(检出不完整、存在 switched 或 externals 路径)')
    # P1-A2：下一批启动前直接核查工作副本是否存在未解决的文本、属性或目录树冲突！
    if wc_snap.has_conflicts or any(e.has_conflict for e in wc_snap.entries):
        conflict_paths = sorted({
            _normalize_rel_path(e.path) or '<工作副本根目录>'
            for e in wc_snap.entries
            if e.has_conflict
        })
        drifts.append(
            f'<工作副本>(存在未解决的 SVN 冲突：{", ".join(conflict_paths[:5]) or "未知路径"}，禁止启动下一批)'
        )

    dirty_paths: set[str] = set()
    for e in wc_snap.entries:
        rel_p = _normalize_rel_path(e.path)
        if e.wc_item == 'unversioned' and rel_p in baseline_unv:
            continue
        rev_drifted = (
            not e.wc_copied
            and e.wc_item not in ('added', 'unversioned', 'ignored', 'external', 'none')
            and e.wc_revision is not None
            and e.wc_revision > 0
            and int(e.wc_revision) != int(journal.baseline.wc_revision)
        )
        if (
            rev_drifted
            or e.has_conflict
            or e.wc_copied
            or e.wc_switched
            or e.moved_from
            or e.moved_to
            or e.wc_item in ('modified', 'added', 'deleted', 'replaced', 'missing', 'obstructed', 'unversioned', 'conflicted')
            or e.wc_props in ('modified', 'conflicted')
        ):
            dirty_paths.add(rel_p)
    for rel_p in set(props_map.keys()) | set(journal.baseline.tracked_props_sha256.keys()):
        if props_map.get(rel_p, {}) != journal.baseline.tracked_props_sha256.get(rel_p, {}):
            dirty_paths.add(rel_p)

    # 2) P1-02 核心：取「当前脏/变版路径 ∪ 前批应保留路径 ∪ 前批已登记辅助材料」的并集逐项核验！
    all_check_paths = dirty_paths | set(expected_map.keys()) | set(created_unv_prev.keys())
    for rel_p in sorted(all_check_paths):
        live = capture_path_snapshot(
            journal.target_wc_path,
            rel_p,
            wc_snapshot=wc_snap,
            all_props_sha256=props_map,
            cancel_token=cancel_token,
        )
        if rel_p in created_unv_prev:
            if (not live.exists) or live.wc_item != 'unversioned' or live.content_sha256 != created_unv_prev[rel_p]:
                drifts.append(f'{rel_p}(前批辅助文件在批次间丢失或被外部修改)')
            continue
        exp = expected_map.get(rel_p)
        if exp is None:
            is_uncommitted_add = live.wc_item == 'added' and (live.wc_revision is None or live.wc_revision <= 0)
            if (
                not live.wc_copied
                and not is_uncommitted_add
                and live.wc_revision is not None
                and live.wc_revision > 0
                and int(live.wc_revision) != int(journal.baseline.wc_revision)
            ):
                drifts.append(f'{rel_p or "<工作副本根目录>"}(修订号变为 r{live.wc_revision}，偏离合并基线 r{journal.baseline.wc_revision})')
            else:
                drifts.append(f'{rel_p or "<工作副本根目录>"}(批次间出现未登记的外部修改)')
            continue

        is_exp_uncommitted_add = exp.wc_item == 'added' and (exp.wc_revision is None or exp.wc_revision <= 0)
        rev_changed = (
            (not live.wc_copied)
            and (not is_exp_uncommitted_add)
            and live.wc_revision != exp.wc_revision
        )
        if (
            live.exists != exp.exists
            or live.node_kind != exp.node_kind
            or live.content_sha256 != exp.content_sha256
            or live.props_sha256 != exp.props_sha256
            or live.wc_item != exp.wc_item
            or live.wc_props != exp.wc_props
            or live.wc_copied != exp.wc_copied
            or live.wc_switched != exp.wc_switched
            or live.wc_tree_conflicted != exp.wc_tree_conflicted
            or live.moved_from != exp.moved_from
            or live.moved_to != exp.moved_to
            or rev_changed
        ):
            drifts.append(
                f'{rel_p or "<工作副本根目录>"}(前序批次结果已失效：当前状态 {live.wc_item}/r{live.wc_revision} 与已核实结果 {exp.wc_item}/r{exp.wc_revision} 不一致)'
            )

    if drifts:
        raise JournalIntegrityError(
            f'WC_EXTERNAL_DRIFT_BEFORE_BATCH: 批次写前连续性校验失败（前置结果已失效或检测到外部变更，已暂停后续写入）：{"；".join(drifts[:5])}'
        )


def record_batch_intent(
    journal: MergeTaskJournal,
    *,
    batch_id: str,
    batch_index: int,
    source_revisions: tuple[int, ...],
    mode: str,
    source_peg_rev: int,
    intended_paths: tuple[str, ...],
    intended_hunk_ids: tuple[str, ...] = (),
    merge_left_rev: int | None = None,
    merge_right_rev: int | None = None,
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[MergeTaskJournal, BatchJournalRecord]:
    """写前落盘本批合并意图：严格重算审批指纹、校验历史计划/差异块/模式约束、磁盘版本 CAS、无部分回滚及完整写前连续性。"""
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    if journal.baseline is None:
        raise JournalIntegrityError('缺少干净合并恢复基准，禁止记录写入批次意图。')
    if not journal.approval_bound or not journal.approval_fingerprint:
        raise JournalIntegrityError('当前任务尚未绑定已通过的 Stage 2 审批计划（或更新后尚未重新预检），禁止记录合并批次。')
    if journal.task_state in ('manual_takeover', 'rolled_back', 'aborted', 'update_only', 'recheck_required', 'updating', 'rollback_in_progress'):
        raise JournalIntegrityError(f'任务当前状态为 `{journal.task_state}`，禁止继续调度任何写入批次。')
    if any(u.status in ('intent_logged', 'interrupted') for u in journal.update_records):
        raise JournalIntegrityError('存在未决的预合并更新记录，禁止登记合并批次。')
    if any(b.status in ('intent_logged', 'executing', 'interrupted_unknown', 'paused_conflict', 'failed') for b in journal.batches):
        raise JournalIntegrityError('前序合并批次尚未完成（存在未落账、冲突或失败批次），已冻结后续批次登记。')
    if any(not is_batch_verified_completed(b) for b in journal.batches):
        raise JournalIntegrityError('前序合并批次存在未解决冲突、外部污染或缺少独立写后证据的路径，已冻结后续批次登记，请先核实或回滚。')
    # P1-02：只要发生过部分回滚或中断回滚（现场已不再与原计划连续），严禁直接续跑后续批次！
    if any(
        rb.status in ('intent_logged', 'executing', 'interrupted', 'partial_completed', 'completed', 'failed') or bool(rb.reverted_paths)
        for rb in journal.rollback_records
    ):
        raise JournalIntegrityError('任务已执行过精准回滚（含部分回滚或中断回滚），原有前置合并结果已失效，禁止继续登记后续合并批次。')

    # P1-01 / P1-A：每次登记批次前重新计算并严格比对审批指纹（含 skipped_revisions 与 planned_batch_specs！）
    expected_fp = compute_journal_approval_fingerprint(
        project_id=journal.project_id,
        direction_id=journal.direction_id,
        source_url=journal.source_url,
        target_url=journal.target_url,
        repo_uuid=journal.baseline.repo_uuid,
        wc_path=journal.baseline.wc_path,
        baseline_rev=journal.baseline.wc_revision,
        preflight_snapshot_fingerprint=journal.preflight_snapshot_fingerprint,
        selected_revisions=journal.selected_revisions,
        planned_batches=journal.planned_batches,
        planned_batch_specs=journal.planned_batch_specs,
        skipped_revisions=journal.skipped_revisions,
        approved_hunk_ids=journal.approved_hunk_ids,
        excluded_hunk_ids=journal.excluded_hunk_ids,
        confirmed_logic_risk_bindings=journal.confirmed_logic_risk_bindings,
    )
    if journal.approval_fingerprint != expected_fp:
        raise JournalIntegrityError(
            'APPROVAL_FINGERPRINT_MISMATCH: 任务日志的选版范围、批次计划或差异块审批与已签发审批指纹不匹配，已强制拒绝登记批次。'
        )

    clean_bid = str(batch_id or '').strip() or f'batch-{batch_index:03d}-{uuid.uuid4().hex[:6]}'
    if any(b.batch_id == clean_bid for b in journal.batches):
        raise JournalIntegrityError(f'批次标识重复：{clean_bid}')

    rev_tuple = tuple(int(r) for r in source_revisions)
    if not rev_tuple:
        raise JournalIntegrityError('批次修订号列表不能为空。')
    if rev_tuple != tuple(sorted(set(rev_tuple))):
        raise JournalIntegrityError(f'批次修订号必须严格递增且无重复：{rev_tuple}')

    selected_set = set(journal.selected_revisions)
    if not set(rev_tuple).issubset(selected_set):
        raise JournalIntegrityError(f'批次修订号 {rev_tuple} 超出本次锁定的手动选版范围 {journal.selected_revisions}。')

    already_executed = {r for b in journal.batches for r in b.source_revisions}
    if already_executed.intersection(rev_tuple):
        raise JournalIntegrityError(f'批次修订号 {rev_tuple} 包含已登记修订号，禁止重复执行批次。')

    # 严格核对计划批次顺序与强约束规范（PlannedBatchSpec）
    remaining_specs = [s for s in journal.planned_batch_specs if not already_executed.intersection(s.revisions)]
    if not remaining_specs:
        raise JournalIntegrityError('所有获批计划批次均已登记，禁止追加额外批次。')
    next_spec = remaining_specs[0]
    if rev_tuple != next_spec.revisions:
        raise JournalIntegrityError(
            f'批次修订号 {rev_tuple} 与下一个获批计划批次 {next_spec.revisions} 不一致（禁止跳批、乱序或跨未选修订合并）。'
        )

    clean_mode = str(mode or '').strip()
    if clean_mode not in next_spec.allowed_modes:
        raise JournalIntegrityError(
            f'APPROVAL_MODE_VIOLATION: 批次 {rev_tuple} 仅允许使用模式 {next_spec.allowed_modes}（禁止对部分批准/拆分修订执行 `{clean_mode}`）。'
        )
    if next_spec.source_peg_rev > 0 and int(source_peg_rev) != int(next_spec.source_peg_rev):
        raise JournalIntegrityError(
            f'APPROVAL_PEG_MISMATCH: 批次 {rev_tuple} 的源定位版本 @{source_peg_rev} 与获批版本 @{next_spec.source_peg_rev} 不一致。'
        )

    # 核对 merge_left_rev / merge_right_rev 不得跨越任何未选修订
    if merge_left_rev is not None and merge_right_rev is not None:
        if int(merge_right_rev) != rev_tuple[-1] or int(merge_left_rev) >= rev_tuple[0]:
            raise JournalIntegrityError(
                f'非法合并区间 -r {merge_left_rev}:{merge_right_rev}（与本批修订 {rev_tuple} 不匹配）。'
            )
        span_revs = set(range(int(merge_left_rev) + 1, int(merge_right_rev) + 1))
        unapproved_in_span = span_revs - set(rev_tuple)
        if unapproved_in_span:
            raise JournalIntegrityError(
                f'合并区间 -r {merge_left_rev}:{merge_right_rev} 跨越未批准修订 {sorted(unapproved_in_span)}，已强制拦截。'
            )

    norm_intended_list: list[str] = []
    for p in intended_paths:
        n_rel, _ = resolve_safe_wc_path(journal.target_wc_path, p)
        norm_intended_list.append(n_rel)
    norm_intended = tuple(sorted(set(norm_intended_list)))
    non_root_intended = tuple(p for p in norm_intended if p)

    # P1-A：严禁空批准路径批次、严禁仅申报根目录 `('',)`、严禁漏报或越界申报目标文件路径！
    if not next_spec.approved_paths:
        raise JournalIntegrityError(
            f'APPROVAL_NO_EXECUTABLE_PATHS: 批次 {rev_tuple} 没有任何获批待执行文件路径，禁止登记写入批次。'
        )
    if not non_root_intended:
        raise JournalIntegrityError(
            f'APPROVAL_ROOT_ONLY_FORBIDDEN: 批次 {rev_tuple} 必须申报具体获批文件路径，禁止仅申报工作副本根目录。'
        )
    if next_spec.excluded_paths:
        hit_excluded = sorted(set(non_root_intended) & set(next_spec.excluded_paths))
        if hit_excluded:
            raise JournalIntegrityError(
                f'APPROVAL_PATH_EXCLUDED: 批次拟写入路径包含已排除文件 {hit_excluded}，已强制拒绝。'
            )

    approved_set = set(next_spec.approved_paths)
    approved_ancestors: set[str] = set()
    for ap in approved_set:
        parts = ap.split('/')
        for idx_seg in range(1, len(parts)):
            approved_ancestors.add('/'.join(parts[:idx_seg]))
    allowed_intended = approved_set | approved_ancestors
    unapproved_paths = sorted(p for p in non_root_intended if p not in allowed_intended)
    if unapproved_paths:
        raise JournalIntegrityError(
            f'APPROVAL_PATH_OUT_OF_SCOPE: 批次拟写入路径 {unapproved_paths} 超出获批路径范围 {list(next_spec.approved_paths)}，已强制拒绝。'
        )
    missing_intended = sorted(approved_set - set(non_root_intended))
    if missing_intended:
        raise JournalIntegrityError(
            f'APPROVAL_INTENDED_INCOMPLETE: 批次拟写入路径缺少获批文件 {missing_intended}，禁止局部静默跳过。'
        )

    # P1-A：同文件差异块拆分必须显式绑定获批差异块清单（且任何显式传入的 intended_hunk_ids 必须与获批清单严格一致）
    norm_intended_hunks = tuple(sorted(set(str(h) for h in intended_hunk_ids if str(h).strip())))
    expected_hunks = tuple(sorted(set(next_spec.approved_hunk_ids)))
    if next_spec.same_file_split_paths:
        if not norm_intended_hunks:
            raise JournalIntegrityError(
                f'APPROVAL_HUNKS_REQUIRED: 批次 {rev_tuple} 包含同文件差异块拆分 {list(next_spec.same_file_split_paths)}，必须显式声明 intended_hunk_ids。'
            )
    if norm_intended_hunks and expected_hunks and norm_intended_hunks != expected_hunks:
        raise JournalIntegrityError(
            f'APPROVAL_HUNKS_MISMATCH: 批次声明的差异块集合与获批待执行差异块不一致（已拒绝）。'
        )
    recorded_intended_hunks = norm_intended_hunks or expected_hunks

    wc_snap = get_working_copy_snapshot(journal.target_wc_path, check_remote=False, cancel_token=cancel_token)
    if wc_snap.info.repo_uuid != journal.baseline.repo_uuid or (
        canonical_svn_url(wc_snap.info.url) != canonical_svn_url(journal.baseline.target_url)
    ):
        raise JournalIntegrityError('目标工作副本身份已偏离基线，禁止登记合并批次。')
    props_map = capture_wc_all_props_sha256(journal.target_wc_path, cancel_token=cancel_token)

    # P0-01 / P1-02：严格检验写前工作副本连续性（覆盖外部保存、手工还原、单文件提交与整体切版）
    _verify_pre_batch_continuity(journal, wc_snap, props_map, cancel_token=cancel_token)

    capture_targets = tuple(sorted(set(norm_intended) | {''}))
    pre_snaps = {
        p: capture_path_snapshot(
            journal.target_wc_path,
            p,
            wc_snapshot=wc_snap,
            all_props_sha256=props_map,
            cancel_token=cancel_token,
        )
        for p in capture_targets
    }

    batch = BatchJournalRecord(
        batch_id=clean_bid,
        batch_index=int(batch_index),
        source_revisions=rev_tuple,
        mode=clean_mode,
        source_url=journal.source_url,
        source_peg_rev=int(source_peg_rev),
        merge_left_rev=merge_left_rev,
        merge_right_rev=merge_right_rev,
        intended_paths=norm_intended,
        intended_hunk_ids=recorded_intended_hunks,
        pre_batch_snapshots=pre_snaps,
        status='intent_logged',
        started_at=_utc_now_iso(),
    )
    updated = replace(
        journal,
        task_state='executing',
        batches=(*journal.batches, batch),
    )
    saved = save_task_journal(updated, tasks_dir=tasks_dir)
    return saved, batch


def mark_batch_executing(
    journal: MergeTaskJournal,
    *,
    batch_id: str,
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """将已落盘意图的批次标记为 `executing`（强制核对磁盘版本 CAS、终态、前序完成度与工作副本实时无冲突）。"""
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    for b in journal.batches:
        if b.batch_id != batch_id and not is_batch_verified_completed(b):
            raise JournalIntegrityError(
                f'WC_PRIOR_BATCH_UNVERIFIED_BEFORE_EXEC: 前序批次 {b.batch_id} 尚未通过完整核实（可能存在冲突或污染），'
                f'已阻止批次 {batch_id} 进入 executing 状态。'
            )

    # P1-A2：意图转执行前直接复查工作副本实时 SVN 冲突（文本、属性、目录树），禁止带冲突推进！
    try:
        wc_snap = get_working_copy_snapshot(journal.target_wc_path, check_remote=False, cancel_token=cancel_token)
    except CodeMergeSvnError as exc:
        raise JournalIntegrityError(
            f'WC_STATUS_CHECK_FAILED_BEFORE_EXEC: 批次 {batch_id} 启动前核查工作副本状态失败，已阻止进入 executing 状态：{sanitize_journal_summary(str(exc))}'
        ) from exc
    if wc_snap.has_conflicts or any(e.has_conflict for e in wc_snap.entries):
        conflict_paths = sorted({
            _normalize_rel_path(e.path) or '<工作副本根目录>'
            for e in wc_snap.entries
            if e.has_conflict
        })
        raise JournalIntegrityError(
            f'WC_UNRESOLVED_CONFLICT_BEFORE_EXEC: 批次 {batch_id} 启动前检测到未解决的 SVN 冲突'
            f'（{"、".join(conflict_paths[:5]) or "未知路径"}），已阻止进入 executing 状态。'
        )

    new_batches: list[BatchJournalRecord] = []
    matched = False
    for b in journal.batches:
        if b.batch_id == batch_id:
            if b.status != 'intent_logged':
                raise JournalIntegrityError(f'批次 {batch_id} 状态为 {b.status}，无法切换为 executing。')
            matched = True
            new_batches.append(replace(b, status='executing'))
        else:
            new_batches.append(b)
    if not matched:
        raise JournalIntegrityError(f'未找到批次记录：{batch_id}')
    return save_task_journal(replace(journal, task_state='executing', batches=tuple(new_batches)), tasks_dir=tasks_dir)


def record_batch_result(
    journal: MergeTaskJournal,
    *,
    batch_id: str,
    status: str,
    actual_changed_paths: tuple[str, ...],
    created_unversioned_paths: tuple[str, ...] = (),
    expected_post_sha256: dict[str, str] | None = None,
    expected_post_props_sha256: dict[str, dict[str, str]] | None = None,
    expected_created_unversioned_sha256: dict[str, str] | None = None,
    applied_hunk_ids: tuple[str, ...] = (),
    error_code: str = '',
    error_summary: str = '',
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """写后复读工作副本实际内容指纹与属性指纹并落盘登记本批结果。

    P0-01 / P0-A / P1-A / P1-B 硬安全约束：
    - 写入前强制校验磁盘版本 CAS 与终态约束（由任务级文件互斥锁保护原子性）；
    - `status == 'completed'` 时必须逐项对账：不得遗漏获批文件、不得越界包含非获批路径、同文件拆分必须精确匹配获批 `applied_hunk_ids`；
    - 每个拟归属自动撤销的路径都必须同时具备：可信写前快照 + 独立写后内容预期指纹（非目录）+ 独立写后属性预期指纹（含根目录 `""`）；
    - P0-A：冲突辅助文件只允许来自真实 SVN `<conflict>` 元数据（严禁凭调用方 `created_unversioned_paths` 认领普通未跟踪文件），且每个冲突辅助文件都必须通过独立的 `expected_created_unversioned_sha256` 核验；缺失或指纹不符时整组（含主文件与材料）均不予自动撤销归属！
    """
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    if status not in ('completed', 'paused_conflict', 'failed'):
        raise JournalIntegrityError(f'非法批次结束状态：{status}')

    target_batch = next((b for b in journal.batches if b.batch_id == batch_id), None)
    if target_batch is None:
        raise JournalIntegrityError(f'未找到批次记录：{batch_id}')
    if target_batch.status not in ('intent_logged', 'executing'):
        raise JournalIntegrityError(f'批次 {batch_id} 已处于终态 {target_batch.status}，禁止重复落账。')

    norm_changed_list: list[str] = []
    for p in actual_changed_paths:
        n_rel, _ = resolve_safe_wc_path(journal.target_wc_path, p)
        norm_changed_list.append(n_rel)
    norm_changed = tuple(sorted(set(norm_changed_list)))
    norm_changed_set = set(norm_changed)

    wc_snap = get_working_copy_snapshot(journal.target_wc_path, check_remote=False, cancel_token=cancel_token)
    props_map = capture_wc_all_props_sha256(journal.target_wc_path, cancel_token=cancel_token)

    # P1-A / S3B-R2-3：当申报 `status == 'completed'` 时，逐项核对获批路径集合与同文件拆分差异块集合；
    # 对于 `native_merge` 模式且本批确实推进了 `svn:mergeinfo` 属性时，允许因多修订净零抵消或三方自然收敛而未变化的目标文件。
    batch_spec = next(
        (s for s in journal.planned_batch_specs if s.revisions == target_batch.source_revisions),
        None,
    )
    norm_applied_hunks = tuple(sorted(set(str(h) for h in applied_hunk_ids if str(h).strip())))
    if status == 'completed':
        required_files = set(batch_spec.approved_paths) if batch_spec is not None else {p for p in target_batch.intended_paths if p}
        missing_req = sorted(required_files - norm_changed_set)
        if missing_req:
            mergeinfo_advanced = False
            if target_batch.mode == 'native_merge':
                for mp in norm_changed_set:
                    pre_ms = target_batch.pre_batch_snapshots.get(mp)
                    pre_mp = dict(pre_ms.props_sha256) if pre_ms is not None else {}
                    live_mp = dict(sorted(props_map.get(mp, {}).items()))
                    if live_mp.get('svn:mergeinfo') != pre_mp.get('svn:mergeinfo'):
                        mergeinfo_advanced = True
                        break
            if not mergeinfo_advanced:
                raise JournalIntegrityError(
                    f'BATCH_RESULT_MISSING_APPROVED_PATHS: 批次 {batch_id} 申报 completed，但缺少已批准目标文件 {missing_req}，禁止误标完成。'
                )
        allowed_ancestors: set[str] = set()
        for rp in required_files:
            parts = rp.split('/')
            for idx_seg in range(1, len(parts)):
                allowed_ancestors.add('/'.join(parts[:idx_seg]))
        allowed_result_scope = required_files | allowed_ancestors
        out_of_scope = sorted(p for p in norm_changed_set if p and p not in allowed_result_scope)
        if out_of_scope:
            raise JournalIntegrityError(
                f'BATCH_RESULT_OUT_OF_SCOPE_PATHS: 批次 {batch_id} 申报 completed，但包含未批准路径 {out_of_scope}，禁止误标完成。'
            )
        if batch_spec is not None and batch_spec.same_file_split_paths:
            exp_hunks = tuple(sorted(set(batch_spec.approved_hunk_ids)))
            if not norm_applied_hunks or norm_applied_hunks != exp_hunks:
                raise JournalIntegrityError(
                    f'BATCH_RESULT_HUNK_MISMATCH: 同文件拆分批次 {batch_id} 实际应用的差异块与获批清单不一致，禁止宣告完成。'
                )
        elif norm_applied_hunks and target_batch.intended_hunk_ids and norm_applied_hunks != tuple(sorted(set(target_batch.intended_hunk_ids))):
            raise JournalIntegrityError(
                f'BATCH_RESULT_HUNK_MISMATCH: 批次 {batch_id} 申报的 applied_hunk_ids 与意图不一致，禁止宣告完成。'
            )

    post_snaps: dict[str, PathStateSnapshot] = {}
    contaminated: list[str] = []
    unverified: list[str] = []
    unverified_unv: list[str] = []
    exp_sha_map = {_normalize_rel_path(k): str(v) for k, v in (expected_post_sha256 or {}).items()}
    exp_props_map = {_normalize_rel_path(k): dict(sorted(v.items())) for k, v in (expected_post_props_sha256 or {}).items()}
    exp_unv_sha_map = {_normalize_rel_path(k): str(v) for k, v in (expected_created_unversioned_sha256 or {}).items()}

    for p in norm_changed:
        try:
            snap = capture_path_snapshot(
                journal.target_wc_path,
                p,
                wc_snapshot=wc_snap,
                all_props_sha256=props_map,
                cancel_token=cancel_token,
            )
        except ConflictMetadataError:
            unverified.append(p)
            continue
        post_snaps[p] = snap

        # 1) 必须具备写前可信快照（未在写前登记的路径不能证明写前干净归属）
        if p not in target_batch.pre_batch_snapshots:
            unverified.append(p)
            continue

        # 2) P0-01：独立写后内容预期核验（非目录路径必须显式提供独立预期指纹；缺失->unverified，不符->contaminated！）
        if snap.node_kind != 'dir':
            if p not in exp_sha_map:
                unverified.append(p)
                continue
            expected_sha = exp_sha_map[p]
            if snap.exists and snap.node_kind == 'file':
                if len(expected_sha) != 64:
                    unverified.append(p)
                    continue
                if snap.content_sha256 != expected_sha:
                    contaminated.append(p)
                    continue
            else:
                if expected_sha != '':
                    contaminated.append(p)
                    continue

        # 3) P0-01：独立写后属性预期核验（所有文件与目录、尤其根目录 `""` 均必须显式提供独立属性指纹；缺失->unverified，不符->contaminated！）
        if p not in exp_props_map:
            unverified.append(p)
            continue
        if snap.props_sha256 != exp_props_map[p]:
            contaminated.append(p)
            continue

    # 扫描工作副本中当前脏路径：识别 actual_changed_paths 之外、且不属于前序已完成批次的新增外部改动（绝不认领！）
    prior_expected = _expected_pre_batch_state_map(journal)
    baseline_unv = set(journal.baseline.unversioned_paths_at_start) if journal.baseline is not None else set()
    external_dirty: list[str] = []
    for e in wc_snap.entries:
        rel_e = _normalize_rel_path(e.path)
        if rel_e in norm_changed_set:
            continue
        if e.wc_item == 'unversioned' and rel_e in baseline_unv:
            continue
        is_dirty = (
            e.has_conflict
            or e.wc_copied
            or e.wc_switched
            or e.wc_item in ('modified', 'added', 'deleted', 'replaced', 'missing', 'obstructed', 'unversioned', 'conflicted')
            or e.wc_props in ('modified', 'conflicted')
        )
        if not is_dirty:
            continue
        prev_snap = prior_expected.get(rel_e)
        if prev_snap is not None:
            cur_snap = capture_path_snapshot(
                journal.target_wc_path, rel_e, wc_snapshot=wc_snap, all_props_sha256=props_map, cancel_token=cancel_token
            )
            if (
                cur_snap.content_sha256 == prev_snap.content_sha256
                and cur_snap.props_sha256 == prev_snap.props_sha256
                and cur_snap.wc_item == prev_snap.wc_item
                and cur_snap.wc_props == prev_snap.wc_props
            ):
                continue
        external_dirty.append(rel_e)

    # P1-A2：落账前直接核查实际 SVN 文本、属性或目录树冲突；若调用方误报 completed，强制降级为 paused_conflict 并保存现场！
    unresolved_conflicts: set[str] = set()
    for p, snap in post_snaps.items():
        if (
            snap.wc_item == 'conflicted'
            or snap.wc_props == 'conflicted'
            or snap.wc_tree_conflicted
            or bool(snap.conflict_aux_paths)
        ):
            unresolved_conflicts.add(p)
    for e in wc_snap.entries:
        if e.has_conflict:
            unresolved_conflicts.add(_normalize_rel_path(e.path))

    effective_status = status
    effective_error_code = error_code
    effective_error_summary = error_summary
    effective_applied_hunks = norm_applied_hunks
    if status == 'completed' and (unresolved_conflicts or wc_snap.has_conflicts):
        effective_status = 'paused_conflict'
        effective_error_code = error_code or 'UNRESOLVED_SVN_CONFLICTS_ON_COMPLETION'
        conflict_desc = '、'.join(p or '<工作副本根目录>' for p in sorted(unresolved_conflicts)[:5]) or '工作副本存在冲突标记'
        guard_msg = f'落账核查发现未解决的 SVN 冲突（{conflict_desc}），已拒绝申报 completed 并暂停批次。'
        effective_error_summary = f'{guard_msg} {error_summary}'.strip() if error_summary else guard_msg
        effective_applied_hunks = ()

    # P0-A：冲突辅助文件只允许来自真实 SVN `<conflict>` 元数据（严禁凭 created_unversioned_paths 认领任意普通未跟踪文件！）
    # 且每个冲突辅助文件必须通过独立 `expected_created_unversioned_sha256` 核验；缺失或指纹不符时整组标记未验证/污染！
    created_map: dict[str, str] = {}
    svn_aux_to_parent: dict[str, str] = {}
    untrusted_set = set(contaminated) | set(unverified)
    if effective_status != 'failed':
        for p, snap in post_snaps.items():
            if p in untrusted_set:
                continue
            for rel_u in snap.conflict_aux_paths:
                svn_aux_to_parent[rel_u] = p

    # 若调用方误传普通非冲突路径进 created_unversioned_paths，绝不认领，显式记录为未验证未跟踪路径
    for raw_u in created_unversioned_paths:
        nu, _ = resolve_safe_wc_path(journal.target_wc_path, raw_u)
        if nu and nu not in svn_aux_to_parent:
            unverified_unv.append(nu)

    for rel_u, parent_p in sorted(svn_aux_to_parent.items()):
        if rel_u in baseline_unv:
            unverified_unv.append(rel_u)
            unverified.append(parent_p)
            continue
        pre_u = target_batch.pre_batch_snapshots.get(rel_u)
        if pre_u is not None and pre_u.exists:
            unverified_unv.append(rel_u)
            unverified.append(parent_p)
            continue
        _, abs_u = resolve_safe_wc_path(journal.target_wc_path, rel_u)
        if not os.path.isfile(abs_u):
            unverified_unv.append(rel_u)
            unverified.append(parent_p)
            continue
        live_u_sha, _ = compute_file_sha256_full(abs_u)
        exp_u_sha = exp_unv_sha_map.get(rel_u, '')
        if len(exp_u_sha) != 64:
            # 缺少独立预期指纹：绝不直接把当前磁盘文件当作可信原始冲突材料！整组降级为人工保留！
            unverified_unv.append(rel_u)
            unverified.append(parent_p)
            continue
        if live_u_sha != exp_u_sha:
            # 落账前已被人工编辑：整组标记污染，绝不自动删除或还原主文件！
            contaminated.append(rel_u)
            contaminated.append(parent_p)
            continue
        created_map[rel_u] = live_u_sha
        if rel_u in external_dirty:
            external_dirty.remove(rel_u)

    updated_batch = replace(
        target_batch,
        status=effective_status,
        post_batch_snapshots=post_snaps,
        actual_changed_paths=norm_changed,
        applied_hunk_ids=effective_applied_hunks or (target_batch.intended_hunk_ids if effective_status == 'completed' else ()),
        contaminated_paths=tuple(sorted(set(contaminated))),
        unverified_paths=tuple(sorted(set(unverified))),
        unverified_unversioned_paths=tuple(sorted(set(unverified_unv))),
        external_unattributed_paths=tuple(sorted(set(external_dirty))),
        created_unversioned_paths=created_map,
        error_code=effective_error_code,
        error_summary=sanitize_journal_summary(effective_error_summary),
        finished_at=_utc_now_iso(),
    )
    new_batches = tuple(updated_batch if b.batch_id == batch_id else b for b in journal.batches)
    next_task_state = (
        'paused'
        if (effective_status in ('paused_conflict', 'failed') or contaminated or unverified or unverified_unv or external_dirty)
        else 'executing'
    )
    return save_task_journal(
        replace(journal, task_state=next_task_state, batches=new_batches),
        tasks_dir=tasks_dir,
    )


def finalize_conflict_batch_completed(
    journal: MergeTaskJournal,
    *,
    batch_id: str,
    manual_resolved_paths: tuple[str, ...] = (),
    ai_resolved_paths: tuple[str, ...] = (),
    expected_post_sha256: dict[str, str] | None = None,
    expected_post_props_sha256: dict[str, dict[str, str]] | None = None,
    applied_hunk_ids: tuple[str, ...] = (),
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """CAS 保护的 `paused_conflict` → `completed` 冲突解决收口函数。

    约束：
    - 仅允许对 `status == 'paused_conflict'` 且无污染/未验证项的批次晋升完成；
    - 全工作副本必须零 SVN 冲突且全部已解决文件零行首残留冲突标记（避免误判 `// =======`）；
    - `manual_resolved_paths`（人工在 IDEA 解决）与 `ai_resolved_paths`（工具原子写入）互斥，均须覆盖全部历史冲突路径；
    - `ai_resolved_paths` 必须核验独立 64 位写后 SHA-256 与属性指纹；
    - 人工解决文件在日志中持久记录于 `manual_resolved_paths`，允许续跑后续批次，但回滚预览强制归入 `manual_keep`。
    """
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    target_batch = next((b for b in journal.batches if b.batch_id == batch_id), None)
    if target_batch is None:
        raise JournalIntegrityError(f'未找到批次记录：{batch_id}')
    if target_batch.status != 'paused_conflict':
        raise JournalIntegrityError(f'批次 {batch_id} 当前状态为 {target_batch.status}，仅允许从 paused_conflict 收口为 completed。')
    if (
        target_batch.contaminated_paths
        or target_batch.unverified_paths
        or target_batch.unverified_unversioned_paths
        or target_batch.external_unattributed_paths
    ):
        raise JournalIntegrityError(
            f'批次 {batch_id} 存在污染、未验证或外部脏路径，禁止直接晋升 completed，请人工核实或回滚。'
        )

    manual_norm: set[str] = set()
    for p in manual_resolved_paths:
        n_rel, _ = resolve_safe_wc_path(journal.target_wc_path, p)
        if n_rel:
            manual_norm.add(n_rel)
    ai_norm: set[str] = set()
    for p in ai_resolved_paths:
        n_rel, _ = resolve_safe_wc_path(journal.target_wc_path, p)
        if n_rel:
            ai_norm.add(n_rel)
    overlap = sorted(manual_norm & ai_norm)
    if overlap:
        raise JournalIntegrityError(f'冲突解决归属重叠（同时申报人工与 AI）：{overlap}')

    prev_conflicted = {
        p for p, snap in target_batch.post_batch_snapshots.items()
        if (
            snap.wc_item == 'conflicted'
            or snap.wc_props == 'conflicted'
            or snap.wc_tree_conflicted
            or bool(snap.conflict_aux_paths)
        )
    }
    missing_resolution = sorted(prev_conflicted - (manual_norm | ai_norm | set(target_batch.ai_resolved_paths)))
    if missing_resolution:
        raise JournalIntegrityError(f'仍有历史冲突路径未明确申报解决方式（manual/ai）：{missing_resolution}')

    persisted_ai = set(target_batch.ai_resolved_paths)
    # 若调用方未重复传入已即时落账的 AI 路径，自动并入（且绝不能同时申报为 manual）
    manual_overlap_persisted = sorted(manual_norm & persisted_ai)
    if manual_overlap_persisted:
        raise JournalIntegrityError(f'冲突路径已由 AI 即时落账，禁止重复申报为人工解决：{manual_overlap_persisted}')
    ai_norm.update(persisted_ai)

    allowed_batch_paths = set(target_batch.actual_changed_paths)
    unknown_declared = sorted((manual_norm | ai_norm) - allowed_batch_paths)
    if unknown_declared:
        raise JournalIntegrityError(f'声明的已解决路径不在该冲突批次变更清单内：{unknown_declared}')

    wc_snap = get_working_copy_snapshot(journal.target_wc_path, check_remote=False, cancel_token=cancel_token)
    if wc_snap.has_conflicts or any(e.has_conflict for e in wc_snap.entries):
        live_c = sorted({_normalize_rel_path(e.path) or '<root>' for e in wc_snap.entries if e.has_conflict})
        raise JournalIntegrityError(f'工作副本仍存在未解决的 SVN 冲突（{"、".join(live_c[:5])}），禁止收口批次。')

    # 检查全部已解决文件零行首残留冲突标记
    for rel_p in sorted(manual_norm | ai_norm):
        _, abs_p = resolve_safe_wc_path(journal.target_wc_path, rel_p)
        if os.path.isfile(abs_p):
            hits = detect_leftover_conflict_markers(abs_p)
            if hits:
                raise JournalIntegrityError(
                    f'文件 `{rel_p}` 仍存在行首残留冲突标记（第 {", ".join(str(x) for x in hits[:6])} 行），禁止收口批次。'
                )

    props_map = capture_wc_all_props_sha256(journal.target_wc_path, cancel_token=cancel_token)
    exp_sha_map = {_normalize_rel_path(k): str(v) for k, v in (expected_post_sha256 or {}).items()}
    exp_props_map = {_normalize_rel_path(k): dict(sorted(v.items())) for k, v in (expected_post_props_sha256 or {}).items()}

    # 校验工作副本不存在本批之外的新外部脏路径
    prior_expected = _expected_pre_batch_state_map(journal)
    baseline_unv = set(journal.baseline.unversioned_paths_at_start) if journal.baseline is not None else set()
    for e in wc_snap.entries:
        rel_e = _normalize_rel_path(e.path)
        if rel_e in allowed_batch_paths:
            continue
        if e.wc_item == 'unversioned' and rel_e in baseline_unv:
            continue
        is_dirty = (
            e.has_conflict
            or e.wc_copied
            or e.wc_switched
            or e.wc_item in ('modified', 'added', 'deleted', 'replaced', 'missing', 'obstructed', 'unversioned', 'conflicted')
            or e.wc_props in ('modified', 'conflicted')
        )
        if not is_dirty:
            continue
        prev_snap = prior_expected.get(rel_e)
        if prev_snap is not None:
            cur_snap = capture_path_snapshot(
                journal.target_wc_path, rel_e, wc_snapshot=wc_snap, all_props_sha256=props_map, cancel_token=cancel_token
            )
            if (
                cur_snap.content_sha256 == prev_snap.content_sha256
                and cur_snap.props_sha256 == prev_snap.props_sha256
                and cur_snap.wc_item == prev_snap.wc_item
                and cur_snap.wc_props == prev_snap.wc_props
            ):
                continue
        raise JournalIntegrityError(f'冲突收口时检测到批次外外部改动 `{rel_e or "<root>"}`，禁止晋升 completed。')

    new_post_snaps = dict(target_batch.post_batch_snapshots)
    demoted_to_manual: set[str] = set()
    for rel_p in sorted(manual_norm | ai_norm):
        snap = capture_path_snapshot(
            journal.target_wc_path,
            rel_p,
            wc_snapshot=wc_snap,
            all_props_sha256=props_map,
            cancel_token=cancel_token,
        )
        if rel_p in ai_norm:
            prev_ai_snap = target_batch.post_batch_snapshots.get(rel_p) if rel_p in persisted_ai else None
            exp_sha = exp_sha_map.get(rel_p) or (prev_ai_snap.content_sha256 if prev_ai_snap is not None else '')
            if snap.exists and snap.node_kind == 'file':
                content_drifted = (len(exp_sha) != 64 or snap.content_sha256 != exp_sha)
            else:
                # S3B-R3-2：AI 应用后文件被人工删除或改为目录/缺失态，同样视作人工改动降级保护
                content_drifted = True
            if prev_ai_snap is not None and (
                snap.exists != prev_ai_snap.exists
                or snap.node_kind != prev_ai_snap.node_kind
                or snap.wc_item != prev_ai_snap.wc_item
            ):
                content_drifted = True
            exp_props = exp_props_map.get(rel_p)
            if exp_props is None and prev_ai_snap is not None:
                exp_props = prev_ai_snap.props_sha256
            props_drifted = (exp_props is None or snap.props_sha256 != exp_props)
            if content_drifted or props_drifted:
                # S3B-R2-4 / S3B-R3-2：AI 应用后开发者在 IDEA 微调/删除保存（且当前零冲突/零行首残留标记），平滑降级为 manual_resolved_paths
                # 既畅通续跑后续批次，又保证回滚预览按 manual_keep 保护开发者的手工修改成果。
                demoted_to_manual.add(rel_p)
        new_post_snaps[rel_p] = snap

    if demoted_to_manual:
        ai_norm -= demoted_to_manual
        manual_norm |= demoted_to_manual

    # 同时刷新本批其余路径（含根目录 `""` 与祖先目录 `svn:mergeinfo`）的实时写后快照，确保未漂移
    for rel_p in sorted(allowed_batch_paths - (manual_norm | ai_norm)):
        prev_s = target_batch.post_batch_snapshots.get(rel_p)
        cur_s = capture_path_snapshot(
            journal.target_wc_path,
            rel_p,
            wc_snapshot=wc_snap,
            all_props_sha256=props_map,
            cancel_token=cancel_token,
        )
        if prev_s is not None and (
            cur_s.content_sha256 != prev_s.content_sha256
            or cur_s.props_sha256 != prev_s.props_sha256
            or cur_s.wc_item != prev_s.wc_item
            or cur_s.wc_props != prev_s.wc_props
        ):
            raise JournalIntegrityError(f'冲突收口时检测到同批非冲突路径 `{rel_p or "<root>"}` 发生漂移，禁止晋升 completed。')
        new_post_snaps[rel_p] = cur_s

    updated_applied = tuple(sorted(set(str(h) for h in applied_hunk_ids if str(h).strip()))) or target_batch.intended_hunk_ids
    merged_manual = tuple(sorted(set(target_batch.manual_resolved_paths) | manual_norm))
    merged_ai = tuple(sorted((set(target_batch.ai_resolved_paths) | ai_norm) - demoted_to_manual))
    updated_batch = replace(
        target_batch,
        status='completed',
        post_batch_snapshots=new_post_snaps,
        applied_hunk_ids=updated_applied,
        manual_resolved_paths=merged_manual,
        ai_resolved_paths=merged_ai,
        created_unversioned_paths={},
        error_code='',
        error_summary='',
        finished_at=_utc_now_iso(),
    )
    new_batches = tuple(updated_batch if b.batch_id == batch_id else b for b in journal.batches)
    all_done = (
        bool(journal.planned_batch_specs)
        and journal.task_state not in _TERMINAL_TASK_STATES
        and all(
            any(b.source_revisions == spec.revisions and is_batch_verified_completed(b) for b in new_batches)
            and all(is_batch_verified_completed(b) for b in new_batches if b.source_revisions == spec.revisions)
            for spec in journal.planned_batch_specs
        )
        and all(is_batch_verified_completed(b) for b in new_batches)
    )
    next_task_state = 'completed' if all_done else 'executing'
    return save_task_journal(
        replace(journal, task_state=next_task_state, batches=new_batches),
        tasks_dir=tasks_dir,
    )


def record_ai_conflict_file_resolved(
    journal: MergeTaskJournal,
    *,
    batch_id: str,
    relative_path: str,
    expected_post_sha256: str,
    expected_post_props_sha256: dict[str, str],
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """Stage 3B S3B-2：单文件 AI 确认应用并执行 `svn resolve` 后即时 CAS 更新预写日志。

    确保即使后续立刻点击「中止并精准回滚」、「暂时关闭」或进程崩溃，回滚预览仍能基于最新 `post_batch_snapshots`
    准确将该工具写入文件识别为 `revertible`，并保留未解决冲突文件的现场保护。
    """
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    target_batch = next((b for b in journal.batches if b.batch_id == batch_id), None)
    if target_batch is None:
        raise JournalIntegrityError(f'未找到批次记录：{batch_id}')
    if target_batch.status != 'paused_conflict':
        raise JournalIntegrityError(f'批次 {batch_id} 当前状态为 {target_batch.status}，仅允许在 paused_conflict 下登记 AI 单文件解冲。')
    norm_rel, abs_p = resolve_safe_wc_path(journal.target_wc_path, relative_path)
    if not norm_rel or norm_rel not in set(target_batch.actual_changed_paths):
        raise JournalIntegrityError(f'路径 `{norm_rel}` 不属于冲突批次 {batch_id} 的实际变更清单。')
    if norm_rel in set(target_batch.manual_resolved_paths):
        raise JournalIntegrityError(f'路径 `{norm_rel}` 已登记为人工解决，禁止改写为 AI 解决。')
    exp_sha = str(expected_post_sha256 or '').strip()
    if len(exp_sha) != 64:
        raise JournalIntegrityError(f'AI 解冲文件 `{norm_rel}` 缺少合法 64 位写后 SHA-256。')

    entry = get_single_path_status_entry(journal.target_wc_path, norm_rel, cancel_token=cancel_token)
    if entry is not None and entry.has_conflict:
        raise JournalIntegrityError(f'AI 解冲文件 `{norm_rel}` 仍存在 SVN 冲突状态，拒绝更新预写日志。')
    if os.path.isfile(abs_p):
        hits = detect_leftover_conflict_markers(abs_p)
        if hits:
            raise JournalIntegrityError(
                f'AI 解冲文件 `{norm_rel}` 仍存在行首残留冲突标记（第 {", ".join(str(x) for x in hits[:6])} 行），拒绝更新日志。'
            )

    wc_snap = get_working_copy_snapshot(journal.target_wc_path, check_remote=False, cancel_token=cancel_token)
    props_map = capture_wc_all_props_sha256(journal.target_wc_path, cancel_token=cancel_token)
    live_snap = capture_path_snapshot(
        journal.target_wc_path,
        norm_rel,
        wc_snapshot=wc_snap,
        all_props_sha256=props_map,
        cancel_token=cancel_token,
    )
    if live_snap.exists and live_snap.node_kind == 'file' and live_snap.content_sha256 != exp_sha:
        raise JournalIntegrityError(f'AI 解冲文件 `{norm_rel}` 磁盘内容指纹与预期不一致，拒绝更新日志。')
    exp_props_norm = dict(sorted((expected_post_props_sha256 or {}).items()))
    if live_snap.props_sha256 != exp_props_norm:
        raise JournalIntegrityError(f'AI 解冲文件 `{norm_rel}` 磁盘属性指纹与预期不一致，拒绝更新日志。')

    prev_snap = target_batch.post_batch_snapshots.get(norm_rel)
    cleared_aux = set(prev_snap.conflict_aux_paths) if prev_snap is not None else set()
    new_created_unv = {
        k: v for k, v in target_batch.created_unversioned_paths.items()
        if k not in cleared_aux
    }
    new_post_snaps = dict(target_batch.post_batch_snapshots)
    new_post_snaps[norm_rel] = live_snap
    new_ai_paths = tuple(sorted(set(target_batch.ai_resolved_paths) | {norm_rel}))
    updated_batch = replace(
        target_batch,
        post_batch_snapshots=new_post_snaps,
        ai_resolved_paths=new_ai_paths,
        created_unversioned_paths=new_created_unv,
    )
    new_batches = tuple(updated_batch if b.batch_id == batch_id else b for b in journal.batches)
    return save_task_journal(
        replace(journal, batches=new_batches),
        tasks_dir=tasks_dir,
    )


def mark_task_completed(
    journal: MergeTaskJournal,
    *,
    tasks_dir: str | None = None,
) -> MergeTaskJournal:
    """Stage 3B S3B-R2-2：全部获批计划批次均通过核验完成后，CAS 将 `task_state` 推进为 `'completed'`。

    注意：`'completed'` 不加入 `_TERMINAL_TASK_STATES`，以保留提交前一键精准回滚能力。
    """
    _verify_journal_disk_cas(journal, tasks_dir=tasks_dir)
    if journal.task_state in _TERMINAL_TASK_STATES:
        raise JournalIntegrityError(f'任务已处于终态 `{journal.task_state}`，禁止改为 completed。')
    if not journal.planned_batch_specs:
        raise JournalIntegrityError('任务缺少 planned_batch_specs，无法核验全部完成。')
    for spec in journal.planned_batch_specs:
        matched = [b for b in journal.batches if b.source_revisions == spec.revisions]
        if not matched or not all(is_batch_verified_completed(b) for b in matched):
            raise JournalIntegrityError(
                f'批次 {spec.revisions} 尚未完整核验通过，禁止将任务标记为 completed。'
            )
    if any(not is_batch_verified_completed(b) for b in journal.batches):
        raise JournalIntegrityError('存在尚未完整核验通过的批次记录，禁止将任务标记为 completed。')
    return save_task_journal(
        replace(journal, task_state='completed'),
        tasks_dir=tasks_dir,
    )


def _try_acquire_os_lock(fd: int) -> bool:
    """对锁文件第 0 字节申请非阻塞系统级独占锁（进程异常退出由操作系统内核自动释放，无残留死锁/回收锁）。"""
    if os.name == 'nt':
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, 'winerror', None) in (32, 33):
                return False
            raise
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (BlockingIOError, OSError) as exc:
        if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise


def _release_os_lock(fd: int) -> None:
    """释放系统级独占锁。"""
    if os.name == 'nt':
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _write_os_lock_diagnostics(fd: int, payload: bytes, *, lock_label: str) -> None:
    """持系统锁期间写入仅作诊断用途的持有者 JSON（第 0 字节留作换行哨兵，不参与互斥判定）。"""
    full_bytes = b'\n' + payload
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(full_bytes)
    written = 0
    while written < len(view):
        chunk_n = os.write(fd, view[written:])
        if chunk_n <= 0:
            raise JournalPersistenceError(f'写入{lock_label}诊断信息失败：short write')
        written += chunk_n
    try:
        os.ftruncate(fd, len(full_bytes))
    except OSError:
        pass
    os.fsync(fd)


@contextmanager
def _exclusive_owner_file_lock(
    mutex_path: str,
    *,
    lock_label: str,
    error_code_prefix: str,
    timeout_sec: float = 3.0,
    process_liveness_checker=None,
):
    """P1-B1：基于系统内核自动释放的短时互斥锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`）。

    - 不使用 `.reclaim` 文件、不依赖进程退出前 `unlink`、不删除锁文件 inode；
    - 持锁进程在任意时刻（含创建后、写 8 字节后、回收途中）被强杀，内核立即自动释放锁。
    - `process_liveness_checker` 参数仅为兼容既有调用签名而保留。
    """
    _ = process_liveness_checker
    lock_dir = os.path.dirname(os.path.abspath(mutex_path))
    try:
        os.makedirs(lock_dir, exist_ok=True)
    except OSError as exc:
        raise JournalPersistenceError(
            f'无法创建{lock_label}目录 `{lock_dir}`：{sanitize_journal_summary(str(exc))}'
        ) from exc

    open_flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0)
    deadline = time.monotonic() + max(0.2, float(timeout_sec))
    lock_fd: int | None = None
    while True:
        candidate_fd: int | None = None
        try:
            candidate_fd = os.open(mutex_path, open_flags, 0o600)
            if _try_acquire_os_lock(candidate_fd):
                lock_fd = candidate_fd
                candidate_fd = None
                break
        except OSError as exc:
            if not (getattr(exc, 'winerror', None) in (32, 33) or exc.errno in (errno.EACCES, errno.EAGAIN)):
                raise JournalPersistenceError(
                    f'无法获取{lock_label}：{sanitize_journal_summary(str(exc))}'
                ) from exc
        finally:
            if candidate_fd is not None:
                try:
                    os.close(candidate_fd)
                except OSError:
                    pass

        if time.monotonic() >= deadline:
            raise JournalIntegrityError(
                f'{error_code_prefix}_CONTENDED: {lock_label}正被其他并发操作持有，已拒绝覆盖写入。'
            )
        time.sleep(0.015)

    cur_pid = os.getpid()
    diag_payload = json.dumps({
        'pid': cur_pid,
        'process_create_time': get_process_create_time(cur_pid),
        'hostname': socket.gethostname(),
        'lock_nonce': uuid.uuid4().hex,
        'acquired_at': _utc_now_iso(),
    }, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    try:
        _write_os_lock_diagnostics(lock_fd, diag_payload, lock_label=lock_label)
    except Exception as exc:
        try:
            _release_os_lock(lock_fd)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass
        if isinstance(exc, JournalPersistenceError):
            raise
        raise JournalPersistenceError(
            f'写入{lock_label}诊断信息失败（已释放系统锁）：{sanitize_journal_summary(str(exc))}'
        ) from exc

    try:
        yield
    finally:
        try:
            _release_os_lock(lock_fd)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def batch_has_unresolved_conflict(batch: BatchJournalRecord) -> bool:
    """判断批次落账快照中是否仍存在未解决的 SVN 文本、属性或目录树冲突。"""
    for snap in batch.post_batch_snapshots.values():
        if (
            snap.wc_item == 'conflicted'
            or snap.wc_props == 'conflicted'
            or snap.wc_tree_conflicted
            or bool(snap.conflict_aux_paths)
        ):
            return True
    return False


def is_batch_verified_completed(batch: BatchJournalRecord) -> bool:
    """统一判定批次是否已完整核实完成（恢复核查、人工接管摘要与下一批门禁共用同一标准）。"""
    if batch.status != 'completed':
        return False
    if (
        batch.contaminated_paths
        or batch.unverified_paths
        or batch.unverified_unversioned_paths
        or batch.external_unattributed_paths
    ):
        return False
    if batch_has_unresolved_conflict(batch):
        return False
    return True


def batch_affected_by_live_conflicts(batch: BatchJournalRecord, live_conflict_paths: set[str]) -> set[str]:
    """P1-A2：返回本批涉及路径与工作副本实时未解决冲突路径的交集（不连带降级无关批次）。"""
    if not live_conflict_paths:
        return set()
    batch_paths = (
        set(batch.actual_changed_paths)
        | set(batch.intended_paths)
        | set(batch.post_batch_snapshots.keys())
        | set(batch.created_unversioned_paths.keys())
    )
    return batch_paths & live_conflict_paths


def _scan_latest_task_id_for_wc(wc_key: str, *, tasks_dir: str) -> str:
    """P1-B2 兜底：当 `active_index.json` 缺失某工作副本映射时，只读扫描已落盘的 `merge_journal.json` 找回对应任务。"""
    if not wc_key or not os.path.isdir(tasks_dir):
        return ''
    best_key: tuple[str, str, int, str] | None = None
    best_tid = ''
    try:
        entries = list(os.scandir(tasks_dir))
    except OSError:
        return ''
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        jpath = os.path.join(entry.path, 'merge_journal.json')
        if not os.path.isfile(jpath):
            continue
        try:
            with open(jpath, 'r', encoding='utf-8') as stream:
                data = json.load(stream)
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if normalize_wc_key(str(data.get('target_wc_path') or '')) != wc_key:
            continue
        tid = str(data.get('task_id') or entry.name).strip()
        if not tid or any(ch in tid for ch in ('/', '\\', '..')):
            continue
        cand_key = (
            str(data.get('updated_at') or ''),
            str(data.get('created_at') or ''),
            int(data.get('journal_revision') or 0),
            tid,
        )
        if best_key is None or cand_key > best_key:
            best_key = cand_key
            best_tid = tid
    return best_tid
