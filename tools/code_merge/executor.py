# -*- coding: utf-8 -*-
"""AI 代码合并 Stage 3B 受控写入执行器与冲突 AI 辅助闭环（无 QWidget 依赖）。

硬安全约束：
- 全部写入与冲突 AI 入口统一受 `STAGE3B_EXECUTION_ENABLED` 门控（默认 False 拒绝执行）；
- 严禁自动 `svn commit`、`update`、`switch` 或使用 `--accept theirs-full|mine-full`；
- `native_merge` 必须携带 `--accept postpone`，并将工作副本根目录 `""` 及祖先目录变更的 `svn:mergeinfo` 纳入独立属性归属核验；
- `partial_hunk_apply` 严格保持原文件编码（UTF-8 / UTF-8-SIG / GB18030）、逐行 EOL（CRLF / LF）及 EOF 换行有无，零模糊匹配；
- AI 冲突辅助仅在用户主动触发时调用严格内网/本机模型通道，仅替换冲突块字节区间，且须人工确认后才写入并执行单文件纯文本 `svn resolve --accept working --depth empty`。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from typing import Callable

from tools.code_merge.diff_hunks import (
    assess_hunk_against_lines,
    hunk_post_lines,
    hunk_pre_lines,
    is_config_file_path,
    parse_unified_diff_bytes,
)
from tools.code_merge.journal import (
    JournalIntegrityError,
    MergeTaskJournal,
    _normalize_rel_path,
    capture_wc_all_props_sha256,
    compute_file_sha256_full,
    finalize_conflict_batch_completed,
    is_batch_verified_completed,
    mark_batch_executing,
    mark_task_completed,
    record_ai_conflict_file_resolved,
    record_batch_intent,
    record_batch_result,
)
from tools.code_merge.models import RawDiffHunk, RevisionSplitAssessment, SvnStatusEntry
from tools.code_merge.strict_model_channel import (
    StrictModelBoundaryError,
    build_model_profile_fingerprint,
    post_strict_readonly_chat,
    redact_config_diff_lines,
    redact_model_text,
    resolve_auto_merge_model,
    verify_live_auto_model_auth,
)
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    decode_diagnostic_bytes,
    get_path_conflict_aux_files,
    get_revision_diff_bytes,
    get_single_path_status_entry,
    get_working_copy_snapshot,
    redact_sensitive_text,
)
from tools.code_merge.svn_write_guard import (
    WorkingCopyTaskLock,
    detect_leftover_conflict_markers,
    is_stage3b_execution_enabled,
    resolve_safe_wc_path,
    run_guarded_native_merge,
    run_guarded_text_conflict_resolve,
)

_LINE_START_CONFLICT_OPEN_RE = re.compile(rb'^<{7}(?:[ \t][^\r\n]*)?\r?\n?$')
_LINE_START_CONFLICT_BASE_RE = re.compile(rb'^\|{7}(?:[ \t][^\r\n]*)?\r?\n?$')
_SKIPPED_MERGE_LINE_RE = re.compile(
    r'(?im)^(?:Skipped(?:\s+missing\s+target:|\s+paths:)?|'
    r'(?:已)?(?:跳过|略過)(?:(?:缺失|遗失|遺失)的目标|(?:缺失|遗失|遺失)的目標|的?路径|的?路徑)?[：:]?)'
    r'(?:\s+|[\'"“‘<]|\d)'
)
_LINE_START_CONFLICT_MID_RE = re.compile(rb'^={7}\r?\n?$')
_LINE_START_CONFLICT_END_RE = re.compile(rb'^>{7}(?:[ \t][^\r\n]*)?\r?\n?$')
_JSON_FENCE_RE = re.compile(r'```(?:json)?\s*(.*?)\s*```', re.DOTALL | re.IGNORECASE)


class MergeExecutionError(RuntimeError):
    """Stage 3B 写入执行或冲突处理异常。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ConflictResolutionItem:
    """单个未解决 SVN 冲突项的处置描述。"""

    relative_path: str
    conflict_kind: str  # 'text' | 'prop' | 'tree' | 'mixed'
    conflict_aux_paths: tuple[str, ...] = ()
    can_ai_assist: bool = False
    can_auto_resolve: bool = False
    guidance: str = ''


@dataclass(frozen=True)
class AiConflictProposal:
    """针对单个纯文本冲突文件的 AI 辅助合并建议（尚未写入磁盘）。"""

    relative_path: str
    model_name: str
    proposed_bytes: bytes
    unified_diff: str
    summary: str
    expected_pre_sha256: str
    expected_post_sha256: str
    encoding: str
    dominant_eol: str
    block_count: int


@dataclass(frozen=True)
class MergeRunOutcome:
    """单批或连续执行后的状态机回报。"""

    status: str  # 'completed' | 'paused_conflict' | 'paused_manual' | 'blocked' | 'aborted' | 'failed'
    journal: MergeTaskJournal | None
    current_batch_id: str = ''
    conflicts: tuple[ConflictResolutionItem, ...] = ()
    message: str = ''
    completed_batches: int = 0
    total_batches: int = 0
    ai_calls_made: int = 0


def _ensure_stage3b_enabled() -> None:
    if not is_stage3b_execution_enabled():
        raise MergeExecutionError(
            'STAGE3B_DISABLED',
            'Stage 3B 实际合并写入门禁当前处于关闭状态（STAGE3B_EXECUTION_ENABLED = False）。',
        )


def _decode_preserve_meta(raw_bytes: bytes) -> tuple[str, list[str], list[str], str, bool]:
    """严格探测编码并拆分保留逐行 EOL 与 EOF 换行有无；二进制或不可无损解码字节直接拒绝。"""
    if b'\x00' in raw_bytes:
        raise MergeExecutionError('BINARY_FILE_UNSUPPORTED', '检测到二进制内容（NUL 字节），拒绝部分差异块写入。')

    if raw_bytes.startswith(b'\xef\xbb\xbf'):
        encoding = 'utf-8-sig'
        text = raw_bytes.decode('utf-8-sig')
    else:
        try:
            text = raw_bytes.decode('utf-8')
            encoding = 'utf-8'
        except UnicodeDecodeError:
            try:
                text = raw_bytes.decode('gb18030')
                encoding = 'gb18030'
            except UnicodeDecodeError as exc:
                raise MergeExecutionError(
                    'UNSUPPORTED_ENCODING',
                    f'文件编码无法按 UTF-8 / UTF-8-SIG / GB18030 无损解码，已暂停交人工处理：{exc}',
                ) from exc

    # 逐行解析 CRLF / LF，拒绝孤立 CR（以免静默改写行尾语义）
    lines: list[str] = []
    eols: list[str] = []
    crlf_n = 0
    lf_n = 0
    i = 0
    n = len(text)
    buf_start = 0
    while i < n:
        ch = text[i]
        if ch == '\r':
            if i + 1 < n and text[i + 1] == '\n':
                lines.append(text[buf_start:i])
                eols.append('\r\n')
                crlf_n += 1
                i += 2
                buf_start = i
                continue
            raise MergeExecutionError('UNSUPPORTED_EOL', '文件包含孤立 CR (\\r) 换行符，拒绝自动部分写入。')
        if ch == '\n':
            lines.append(text[buf_start:i])
            eols.append('\n')
            lf_n += 1
            i += 1
            buf_start = i
            continue
        i += 1

    if buf_start < n:
        lines.append(text[buf_start:])
        eols.append('')
        has_eof_newline = False
    else:
        has_eof_newline = bool(n > 0)

    dominant_eol = '\r\n' if crlf_n > lf_n else '\n'
    return encoding, lines, eols, dominant_eol, has_eof_newline


def _encode_preserve_meta(
    encoding: str,
    lines: list[str],
    eols: list[str],
    dominant_eol: str,
    has_eof_newline: bool,
) -> bytes:
    """按原始编码、逐行 EOL 与 EOF 换行状态重新编码。"""
    if not lines:
        return ''.encode(encoding)
    chunks: list[str] = []
    last_idx = len(lines) - 1
    for idx, line in enumerate(lines):
        eol = eols[idx] if idx < len(eols) else dominant_eol
        if idx == last_idx:
            eol = dominant_eol if has_eof_newline else ''
        elif not eol:
            eol = dominant_eol
        chunks.append(line + eol)
    return ''.join(chunks).encode(encoding)


def _atomic_write_bytes(abs_path: str, payload: bytes) -> None:
    """同目录临时文件 + fsync + os.replace 原子写入。"""
    parent = os.path.dirname(abs_path) or '.'
    fd, tmp_path = tempfile.mkstemp(prefix='.ptmerge_', dir=parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _ancestor_dirs_of(paths: tuple[str, ...]) -> set[str]:
    anc: set[str] = set()
    for rp in paths:
        norm = _normalize_rel_path(rp)
        if not norm:
            continue
        parts = norm.split('/')
        for idx in range(1, len(parts)):
            anc.add('/'.join(parts[:idx]))
    return anc


def _classify_conflict_entry(
    wc_root: str,
    entry: SvnStatusEntry,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> ConflictResolutionItem:
    rel_p = _normalize_rel_path(entry.path)
    has_tree = bool(entry.wc_tree_conflicted)
    has_prop = entry.wc_props == 'conflicted'
    has_text = entry.wc_item == 'conflicted'
    aux_paths: tuple[str, ...] = ()
    try:
        aux_paths = tuple(sorted(set(get_path_conflict_aux_files(wc_root, rel_p, cancel_token=cancel_token))))
    except CodeMergeSvnError:
        aux_paths = ()

    if has_tree and not has_text and not has_prop:
        kind = 'tree'
    elif has_prop and not has_text and not has_tree:
        kind = 'prop'
    elif has_text and not has_prop and not has_tree:
        kind = 'text'
    else:
        kind = 'mixed'

    pure_text = kind == 'text'
    guidance = (
        '纯文本冲突：可选 AI 辅助生成建议（确认后应用），或在 IDEA 中人工解决后继续。'
        if pure_text
        else '属性冲突（.prej）或目录树冲突必须转 IDEA / TortoiseSVN 人工处理，禁止自动 svn resolve。'
    )
    return ConflictResolutionItem(
        relative_path=rel_p,
        conflict_kind=kind,
        conflict_aux_paths=aux_paths,
        can_ai_assist=pure_text,
        can_auto_resolve=pure_text,
        guidance=guidance,
    )


def _apply_hunks_bytes_preserve_meta(
    raw_bytes: bytes,
    hunks: list[RawDiffHunk],
    *,
    rel_path: str,
) -> tuple[bytes, str, str, bool]:
    """零模糊在字节级原文件上应用同文件获批差异块，严格保留编码、EOL 与 EOF 换行。"""
    encoding, orig_lines, orig_eols, dominant_eol, orig_eof_nl = _decode_preserve_meta(raw_bytes)
    planned: list[tuple[int, int, tuple[str, ...], bool, bool, str]] = []
    for hunk in hunks:
        if hunk.old_start == 0 and hunk.old_count == 0:
            raise MergeExecutionError('PARTIAL_WHOLE_FILE_UNSUPPORTED', f'部分应用暂不支持整文件新增（{hunk.hunk_id}），请转人工。')
        if hunk.new_start == 0 and hunk.new_count == 0:
            raise MergeExecutionError('PARTIAL_WHOLE_FILE_UNSUPPORTED', f'部分应用暂不支持整文件删除（{hunk.hunk_id}），请转人工。')
        match = assess_hunk_against_lines(
            hunk,
            orig_lines,
            orig_eof_nl,
            exists=True,
            strip_bom_on_line1=(encoding == 'utf-8-sig'),
        )
        if match.status == 'already_present':
            continue
        if match.status != 'exact_match_ready' or not match.match_lines:
            raise MergeExecutionError(
                'PARTIAL_CONTEXT_MISMATCH',
                f'差异块 `{hunk.hunk_id}` 无法在 `{rel_path}` 中精确匹配（状态：{match.status}），已暂停避免误改。',
            )
        start0 = match.match_lines[0] - 1
        pre_len = len(hunk_pre_lines(hunk))
        post_seq = hunk_post_lines(hunk)
        if encoding == 'utf-8-sig' and start0 == 0 and hunk.new_start == 1 and post_seq and post_seq[0].startswith('\ufeff'):
            post_seq = (post_seq[0][1:], *post_seq[1:])
        planned.append((
            start0,
            start0 + pre_len,
            post_seq,
            hunk.old_no_newline,
            hunk.new_no_newline,
            hunk.hunk_id,
        ))

    if not planned:
        return raw_bytes, encoding, dominant_eol, orig_eof_nl

    planned.sort(key=lambda it: (it[0], it[1]))
    max_end = planned[0][1]
    for idx in range(1, len(planned)):
        if planned[idx][0] < max_end:
            raise MergeExecutionError(
                'PARTIAL_HUNK_OVERLAP',
                f'文件 `{rel_path}` 的待应用差异块存在行区间重叠（{planned[idx][5]}），已暂停交人工。',
            )
        max_end = max(max_end, planned[idx][1])

    new_lines = list(orig_lines)
    new_eols = list(orig_eols)
    new_eof_nl = orig_eof_nl
    orig_len = len(orig_lines)
    for start0, end0, post_seq, old_no_nl, new_no_nl, _hid in reversed(planned):
        reached_eof = (end0 == orig_len)
        new_lines[start0:end0] = list(post_seq)
        repl_eols = [dominant_eol] * len(post_seq)
        # 若原片段长度与新片段相同且逐行内容一致，保留逐行原 EOL；否则新行采用 dominant_eol
        if len(post_seq) == (end0 - start0):
            repl_eols = [orig_eols[start0 + i] or dominant_eol for i in range(len(post_seq))]
        new_eols[start0:end0] = repl_eols
        if reached_eof and old_no_nl != new_no_nl:
            new_eof_nl = not new_no_nl
        elif reached_eof and new_no_nl:
            new_eof_nl = False

    new_bytes = _encode_preserve_meta(encoding, new_lines, new_eols, dominant_eol, new_eof_nl)
    return new_bytes, encoding, dominant_eol, new_eof_nl


def _execute_single_batch(
    journal: MergeTaskJournal,
    *,
    batch_index: int,
    spec,
    split_assessments: tuple[RevisionSplitAssessment, ...],
    tasks_dir: str | None,
    cancel_token: SvnCancelToken | None,
    task_lock: WorkingCopyTaskLock,
) -> MergeRunOutcome:
    mode = 'partial_hunk_apply' if spec.requires_partial_hunk_apply else 'native_merge'
    anc_dirs = _ancestor_dirs_of(spec.approved_paths)
    intended_paths = tuple(sorted(set(spec.approved_paths) | (anc_dirs | {''} if mode == 'native_merge' else set())))
    batch_id = f'batch-{batch_index:03d}-{uuid.uuid4().hex[:6]}'
    merge_left = (spec.revisions[0] - 1) if (mode == 'native_merge' and len(spec.revisions) > 1) else None
    merge_right = spec.revisions[-1] if (mode == 'native_merge' and len(spec.revisions) > 1) else None

    journal, batch_rec = record_batch_intent(
        journal,
        batch_id=batch_id,
        batch_index=batch_index,
        source_revisions=spec.revisions,
        mode=mode,
        source_peg_rev=spec.source_peg_rev or spec.revisions[-1],
        intended_paths=intended_paths,
        intended_hunk_ids=spec.approved_hunk_ids if mode == 'partial_hunk_apply' else (),
        merge_left_rev=merge_left,
        merge_right_rev=merge_right,
        tasks_dir=tasks_dir,
        cancel_token=cancel_token,
    )
    journal = mark_batch_executing(
        journal,
        batch_id=batch_id,
        tasks_dir=tasks_dir,
        cancel_token=cancel_token,
    )

    wc_root = journal.target_wc_path
    if mode == 'native_merge':
        try:
            merge_res = run_guarded_native_merge(
                wc_root,
                journal.source_url,
                source_peg_rev=spec.source_peg_rev or spec.revisions[-1],
                source_revisions=spec.revisions,
                cancel_token=cancel_token,
                task_lock=task_lock,
            )
        except CodeMergeSvnError as exc:
            journal = record_batch_result(
                journal,
                batch_id=batch_id,
                status='failed',
                actual_changed_paths=(),
                error_code='NATIVE_MERGE_FAILED',
                error_summary=redact_sensitive_text(str(exc)),
                tasks_dir=tasks_dir,
                cancel_token=cancel_token,
            )
            return MergeRunOutcome(
                status='failed',
                journal=journal,
                current_batch_id=batch_id,
                message=f'批次 {spec.revisions} 原生合并失败：{redact_sensitive_text(str(exc))}',
            )

        wc_snap = get_working_copy_snapshot(wc_root, check_remote=False, cancel_token=cancel_token)
        props_map = capture_wc_all_props_sha256(wc_root, cancel_token=cancel_token)
        entry_by_path = {_normalize_rel_path(e.path): e for e in wc_snap.entries}

        # S3B-4 / S3B-R3-1：检测 `svn merge` 输出中的中英文跳过行（兼容 GB18030/UTF-8 及无空格全角引号），且绝不无条件假定获批路径已变更
        merge_out_text = merge_res.stdout_text or decode_diagnostic_bytes(merge_res.stdout_bytes or b'')
        merge_err_text = merge_res.stderr_text or decode_diagnostic_bytes(merge_res.stderr_bytes or b'')
        skipped_output_lines = [
            ln.strip()
            for ln in f'{merge_out_text}\n{merge_err_text}'.splitlines()
            if _SKIPPED_MERGE_LINE_RE.match(ln.strip())
        ]

        # 约束 2：若根目录 `""` 或祖先目录仅发生 `svn:mergeinfo` 属性变化，纳入 actual_changed_paths 与独立预期属性指纹
        actual_changed_set: set[str] = set()
        exp_sha: dict[str, str] = {}
        exp_props: dict[str, dict[str, str]] = {}
        unexpected_dir_props: list[str] = []
        blocked_missing_or_obstructed: list[str] = []
        mergeinfo_advanced = False

        def _norm_clean_prop(val: str) -> str:
            return 'normal' if val in ('none', 'normal', '') else val

        for ap in spec.approved_paths:
            ent = entry_by_path.get(ap)
            _norm, abs_p = resolve_safe_wc_path(wc_root, ap)
            pre_s = batch_rec.pre_batch_snapshots.get(ap)
            live_ap_props = dict(sorted(props_map.get(ap, {}).items()))
            if ent is not None and ent.wc_item in ('missing', 'obstructed'):
                blocked_missing_or_obstructed.append(ap)
                continue
            if os.path.isdir(abs_p):
                cur_exists = True
                cur_sha = ''
            elif os.path.isfile(abs_p):
                cur_exists = True
                cur_sha, _sz = compute_file_sha256_full(abs_p)
            else:
                cur_exists = False
                cur_sha = ''

            cur_wc_item = ent.wc_item if ent is not None else 'normal'
            cur_wc_props = ent.wc_props if ent is not None else 'none'
            # S3B-R2-3：严格对照本批 pre_batch_snapshots 判断本批是否发生真实变更，严禁用上一批遗留的 ent_dirty 掩盖本批零变更！
            state_changed = (
                pre_s is None
                or cur_exists != pre_s.exists
                or cur_sha != pre_s.content_sha256
                or live_ap_props != pre_s.props_sha256
                or cur_wc_item != pre_s.wc_item
                or _norm_clean_prop(cur_wc_props) != _norm_clean_prop(pre_s.wc_props)
                or (ent is not None and ent.has_conflict)
            )
            if not state_changed:
                continue
            if pre_s is not None and live_ap_props.get('svn:mergeinfo') != pre_s.props_sha256.get('svn:mergeinfo'):
                mergeinfo_advanced = True
            actual_changed_set.add(ap)
            if not os.path.isdir(abs_p):
                exp_sha[ap] = cur_sha
            exp_props[ap] = live_ap_props

        for dir_p in sorted(anc_dirs | {''}):
            pre_s = batch_rec.pre_batch_snapshots.get(dir_p)
            pre_props = dict(pre_s.props_sha256) if pre_s is not None else {}
            live_props = dict(sorted(props_map.get(dir_p, {}).items()))
            if live_props != pre_props:
                changed_prop_names = {
                    k for k in (set(pre_props) | set(live_props))
                    if pre_props.get(k) != live_props.get(k)
                }
                if changed_prop_names.issubset({'svn:mergeinfo'}):
                    if 'svn:mergeinfo' in changed_prop_names:
                        mergeinfo_advanced = True
                    actual_changed_set.add(dir_p)
                    exp_props[dir_p] = live_props
                else:
                    unexpected_dir_props.append(dir_p or '<root>')

        # 收集真实 SVN `<conflict>` 元数据登记的辅助文件指纹
        conflicts: list[ConflictResolutionItem] = []
        exp_unv_sha: dict[str, str] = {}
        for ent in wc_snap.entries:
            if not ent.has_conflict:
                continue
            c_item = _classify_conflict_entry(wc_root, ent, cancel_token=cancel_token)
            conflicts.append(c_item)
            for aux_rel in c_item.conflict_aux_paths:
                _na, aux_abs = resolve_safe_wc_path(wc_root, aux_rel)
                if os.path.isfile(aux_abs):
                    aux_sha, _sz = compute_file_sha256_full(aux_abs)
                    exp_unv_sha[aux_rel] = aux_sha

        has_conflicts = bool(conflicts or wc_snap.has_conflicts)
        # 无任何 Skipped/跳过输出、无缺失/受阻目标且 svn:mergeinfo 已推进时，允许净零抵消或三方自然收敛路径正常完成
        has_skipped = bool(
            skipped_output_lines
            or blocked_missing_or_obstructed
            or (not has_conflicts and not actual_changed_set)
            or (not has_conflicts and not mergeinfo_advanced and any(ap not in actual_changed_set for ap in spec.approved_paths))
        )
        if unexpected_dir_props:
            batch_status = 'failed'
            err_code = 'UNEXPECTED_DIR_PROP_CHANGED'
            err_summary = f'目录属性出现非 svn:mergeinfo 变更：{unexpected_dir_props}'
        elif has_skipped:
            batch_status = 'failed'
            err_code = 'NATIVE_MERGE_TARGET_SKIPPED'
            unchanged_list = [ap for ap in spec.approved_paths if ap not in actual_changed_set]
            detail_skip = (
                '；'.join(skipped_output_lines[:3])
                or (f'目标缺失或受阻：{blocked_missing_or_obstructed[:5]}' if blocked_missing_or_obstructed else '')
                or f'未发生变更且 mergeinfo 未推进：{unchanged_list[:5]}'
            )
            err_summary = f'原生合并存在被跳过或未发生实际变更的目标路径（{detail_skip}），禁止申报完成。'
        elif has_conflicts:
            batch_status = 'paused_conflict'
            err_code = 'SVN_CONFLICT_PAUSED'
            err_summary = f'批次 {spec.revisions} 遇到 {len(conflicts)} 项 SVN 冲突，已暂停等待处理。'
        else:
            batch_status = 'completed'
            err_code = ''
            err_summary = ''

        journal = record_batch_result(
            journal,
            batch_id=batch_id,
            status=batch_status,
            actual_changed_paths=tuple(sorted(actual_changed_set)),
            expected_post_sha256=exp_sha,
            expected_post_props_sha256=exp_props,
            expected_created_unversioned_sha256=exp_unv_sha,
            error_code=err_code,
            error_summary=err_summary,
            tasks_dir=tasks_dir,
            cancel_token=cancel_token,
        )
        latest_b = next((b for b in journal.batches if b.batch_id == batch_id), None)
        if latest_b is not None and latest_b.status == 'paused_conflict':
            return MergeRunOutcome(
                status='paused_conflict',
                journal=journal,
                current_batch_id=batch_id,
                conflicts=tuple(conflicts),
                message=latest_b.error_summary or f'批次 {spec.revisions} 出现冲突，已暂停在当前冲突项。',
            )
        if latest_b is not None and latest_b.status == 'failed':
            return MergeRunOutcome(
                status='failed',
                journal=journal,
                current_batch_id=batch_id,
                message=latest_b.error_summary or f'批次 {spec.revisions} 原生合并核验失败，已暂停交人工核实。',
            )
        if latest_b is not None and not is_batch_verified_completed(latest_b):
            return MergeRunOutcome(
                status='paused_manual',
                journal=journal,
                current_batch_id=batch_id,
                message=f'批次 {spec.revisions} 写后核验存在异常或外部脏路径，已暂停交人工核实。',
            )
        return MergeRunOutcome(
            status='completed',
            journal=journal,
            current_batch_id=batch_id,
            message=f'批次 {spec.revisions} 已完成原生合并并落账。',
        )

    # partial_hunk_apply 路径：严禁调用 svn merge / 写 svn:mergeinfo
    hunk_by_id: dict[str, RawDiffHunk] = {}
    for sa in split_assessments:
        for fp in sa.files:
            for h in fp.hunks:
                hunk_by_id[h.hunk_id] = h

    # S3B-2 / S3B-R2-5：跨进程恢复续跑时 split_assessments 可能为空，按需携 peg_revision 只读拉取并解析本批修订 diff
    if any(hid not in hunk_by_id for hid in spec.approved_hunk_ids):
        for rev_i in spec.revisions:
            try:
                diff_bytes = get_revision_diff_bytes(
                    journal.source_url,
                    int(rev_i),
                    peg_revision=(spec.source_peg_rev or int(rev_i)),
                    cancel_token=cancel_token,
                )
                patches = parse_unified_diff_bytes(
                    diff_bytes,
                    revision=int(rev_i),
                    repo_uuid=journal.source_repo_uuid,
                )
                for p in patches:
                    for h in p.hunks:
                        hunk_by_id[h.hunk_id] = h
            except CodeMergeSvnError as exc:
                msg = f'恢复续跑拉取 r{rev_i} 差异失败：{redact_sensitive_text(str(exc))}'
                journal = record_batch_result(
                    journal,
                    batch_id=batch_id,
                    status='failed',
                    actual_changed_paths=(),
                    error_code='PARTIAL_DIFF_FETCH_FAILED',
                    error_summary=msg,
                    tasks_dir=tasks_dir,
                    cancel_token=cancel_token,
                )
                return MergeRunOutcome(status='failed', journal=journal, current_batch_id=batch_id, message=msg)

    by_file: dict[str, list[RawDiffHunk]] = {}
    missing_hunks: list[str] = []
    for hid in spec.approved_hunk_ids:
        h = hunk_by_id.get(hid)
        if h is None:
            missing_hunks.append(hid)
            continue
        rel = _normalize_rel_path(h.relative_path)
        by_file.setdefault(rel, []).append(h)

    if missing_hunks or set(by_file.keys()) != set(spec.approved_paths):
        msg = f'部分应用差异块缺失或与获批路径不一致（missing={missing_hunks}）。'
        journal = record_batch_result(
            journal,
            batch_id=batch_id,
            status='failed',
            actual_changed_paths=(),
            error_code='PARTIAL_PLAN_MISMATCH',
            error_summary=msg,
            tasks_dir=tasks_dir,
            cancel_token=cancel_token,
        )
        return MergeRunOutcome(status='failed', journal=journal, current_batch_id=batch_id, message=msg)

    # 阶段 1：纯内存预计算全部目标文件字节与预期写后指纹（任一失败零写入）
    prepared: dict[str, tuple[str, str, bytes, str, dict[str, str]]] = {}
    try:
        for rel, file_hunks in sorted(by_file.items()):
            _nr, abs_p = resolve_safe_wc_path(wc_root, rel)
            if not os.path.isfile(abs_p):
                raise MergeExecutionError('PARTIAL_TARGET_MISSING', f'目标文件不存在或不是普通文件：{rel}')
            raw_bytes = open(abs_p, 'rb').read()
            pre_sha = hashlib.sha256(raw_bytes).hexdigest()
            new_bytes, _enc, _eol, _eof_nl = _apply_hunks_bytes_preserve_meta(raw_bytes, file_hunks, rel_path=rel)
            post_sha = hashlib.sha256(new_bytes).hexdigest()
            pre_snap = batch_rec.pre_batch_snapshots.get(rel)
            exp_p = dict(pre_snap.props_sha256) if pre_snap is not None else {}
            prepared[rel] = (abs_p, pre_sha, new_bytes, post_sha, exp_p)
    except (MergeExecutionError, CodeMergeSvnError, OSError) as exc:
        msg = redact_sensitive_text(str(exc))
        journal = record_batch_result(
            journal,
            batch_id=batch_id,
            status='failed',
            actual_changed_paths=(),
            error_code=getattr(exc, 'code', 'PARTIAL_PREPARE_FAILED'),
            error_summary=msg,
            tasks_dir=tasks_dir,
            cancel_token=cancel_token,
        )
        return MergeRunOutcome(status='failed', journal=journal, current_batch_id=batch_id, message=msg)

    # 阶段 2：写前逐文件复验实时 SHA-256 -> 同目录原子写入
    written_paths: list[str] = []
    exp_sha_map: dict[str, str] = {}
    exp_props_map: dict[str, dict[str, str]] = {}
    try:
        for rel in sorted(prepared.keys()):
            abs_p, expected_pre, new_bytes, post_sha, exp_p = prepared[rel]
            live_pre, _sz = compute_file_sha256_full(abs_p)
            if live_pre != expected_pre:
                raise MergeExecutionError('PARTIAL_PRE_DRIFT', f'写入前检测到 `{rel}` 已被外部修改，已中止部分写入。')
            _atomic_write_bytes(abs_p, new_bytes)
            written_paths.append(rel)
            exp_sha_map[rel] = post_sha
            exp_props_map[rel] = dict(sorted(exp_p.items()))
    except (MergeExecutionError, OSError) as exc:
        msg = redact_sensitive_text(str(exc))
        journal = record_batch_result(
            journal,
            batch_id=batch_id,
            status='failed',
            actual_changed_paths=tuple(sorted(written_paths)),
            expected_post_sha256=exp_sha_map,
            expected_post_props_sha256=exp_props_map,
            error_code=getattr(exc, 'code', 'PARTIAL_WRITE_FAILED'),
            error_summary=msg,
            tasks_dir=tasks_dir,
            cancel_token=cancel_token,
        )
        return MergeRunOutcome(status='failed', journal=journal, current_batch_id=batch_id, message=msg)

    journal = record_batch_result(
        journal,
        batch_id=batch_id,
        status='completed',
        actual_changed_paths=tuple(sorted(written_paths)),
        expected_post_sha256=exp_sha_map,
        expected_post_props_sha256=exp_props_map,
        applied_hunk_ids=spec.approved_hunk_ids,
        tasks_dir=tasks_dir,
        cancel_token=cancel_token,
    )
    return MergeRunOutcome(
        status='completed',
        journal=journal,
        current_batch_id=batch_id,
        message=f'批次 {spec.revisions} 已完成部分差异块原子写入（保留原编码与换行符，未改写 svn:mergeinfo）。',
    )


def run_merge_task_batches(
    journal: MergeTaskJournal,
    *,
    split_assessments: tuple[RevisionSplitAssessment, ...],
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeRunOutcome:
    """按计划顺序执行全部剩余批次；无冲突全程零大模型调用，遇冲突或异常立即暂停。"""
    _ensure_stage3b_enabled()
    total = len(journal.planned_batch_specs)
    lock = WorkingCopyTaskLock(journal.target_wc_path, task_id=journal.task_id, tasks_dir=tasks_dir)
    with lock:
        cur_journal = journal
        while True:
            if cancel_token is not None and cancel_token.cancelled:
                return MergeRunOutcome(
                    status='aborted',
                    journal=cur_journal,
                    message='已取消后续批次执行。',
                    completed_batches=sum(1 for b in cur_journal.batches if is_batch_verified_completed(b)),
                    total_batches=total,
                )
            executed_revs = {r for b in cur_journal.batches for r in b.source_revisions}
            remaining = [
                (idx, spec) for idx, spec in enumerate(cur_journal.planned_batch_specs)
                if not executed_revs.intersection(spec.revisions)
            ]
            if not remaining:
                done_n = sum(1 for b in cur_journal.batches if is_batch_verified_completed(b))
                if cur_journal.task_state != 'completed':
                    try:
                        cur_journal = mark_task_completed(cur_journal, tasks_dir=tasks_dir)
                    except JournalIntegrityError as exc:
                        return MergeRunOutcome(
                            status='paused_manual',
                            journal=cur_journal,
                            message=f'全部批次已执行但收口任务完成态失败：{redact_sensitive_text(str(exc))}',
                            completed_batches=done_n,
                            total_batches=total,
                        )
                return MergeRunOutcome(
                    status='completed',
                    journal=cur_journal,
                    message=f'全部 {done_n} 个批次已合并完成（保持本地未提交状态，请使用 IDEA 验证后手动提交）。',
                    completed_batches=done_n,
                    total_batches=total,
                )
            next_idx, next_spec = remaining[0]
            try:
                step = _execute_single_batch(
                    cur_journal,
                    batch_index=next_idx,
                    spec=next_spec,
                    split_assessments=split_assessments,
                    tasks_dir=tasks_dir,
                    cancel_token=cancel_token,
                    task_lock=lock,
                )
            except (JournalIntegrityError, CodeMergeSvnError, MergeExecutionError) as exc:
                return MergeRunOutcome(
                    status='blocked',
                    journal=cur_journal,
                    message=redact_sensitive_text(str(exc)),
                    completed_batches=sum(1 for b in cur_journal.batches if is_batch_verified_completed(b)),
                    total_batches=total,
                )
            cur_journal = step.journal or cur_journal
            if step.status != 'completed':
                return MergeRunOutcome(
                    status=step.status,
                    journal=cur_journal,
                    current_batch_id=step.current_batch_id,
                    conflicts=step.conflicts,
                    message=step.message,
                    completed_batches=sum(1 for b in cur_journal.batches if is_batch_verified_completed(b)),
                    total_batches=total,
                )


def _extract_conflict_byte_blocks(raw_bytes: bytes) -> list[tuple[int, int, bytes, bytes, bytes]]:
    """按行首结构提取全部冲突块的字节区间 `(start, end, mine, base, theirs)`。"""
    blocks: list[tuple[int, int, bytes, bytes, bytes]] = []
    pos = 0
    state = 'outside'
    blk_start = 0
    mine_chunks: list[bytes] = []
    base_chunks: list[bytes] = []
    theirs_chunks: list[bytes] = []

    for line_idx, line in enumerate(raw_bytes.splitlines(keepends=True)):
        line_start = pos
        pos += len(line)
        match_line = line[3:] if (line_idx == 0 and line.startswith(b'\xef\xbb\xbf')) else line
        if state == 'outside':
            if _LINE_START_CONFLICT_OPEN_RE.match(match_line):
                state = 'mine'
                blk_start = line_start
                mine_chunks = []
                base_chunks = []
                theirs_chunks = []
            elif _LINE_START_CONFLICT_MID_RE.match(match_line) or _LINE_START_CONFLICT_END_RE.match(match_line):
                raise MergeExecutionError('MALFORMED_CONFLICT_MARKERS', '检测到不配对的行首冲突标记，请转 IDEA 人工处理。')
        elif state == 'mine':
            if _LINE_START_CONFLICT_OPEN_RE.match(match_line):
                raise MergeExecutionError('NESTED_CONFLICT_MARKERS', '检测到嵌套冲突标记，请转 IDEA 人工处理。')
            if _LINE_START_CONFLICT_BASE_RE.match(match_line):
                state = 'base'
            elif _LINE_START_CONFLICT_MID_RE.match(match_line):
                state = 'theirs'
            else:
                mine_chunks.append(line)
        elif state == 'base':
            if _LINE_START_CONFLICT_MID_RE.match(match_line):
                state = 'theirs'
            else:
                base_chunks.append(line)
        elif state == 'theirs':
            if _LINE_START_CONFLICT_OPEN_RE.match(match_line):
                raise MergeExecutionError('NESTED_CONFLICT_MARKERS', '检测到嵌套冲突标记，请转 IDEA 人工处理。')
            if _LINE_START_CONFLICT_END_RE.match(match_line):
                blocks.append((blk_start, pos, b''.join(mine_chunks), b''.join(base_chunks), b''.join(theirs_chunks)))
                state = 'outside'
            else:
                theirs_chunks.append(line)

    if state != 'outside':
        raise MergeExecutionError('UNCLOSED_CONFLICT_MARKERS', '检测到未闭合的行首冲突标记，请转 IDEA 人工处理。')
    return blocks


def _parse_ai_conflict_json(content: str, *, expected_rel_path: str, expected_count: int) -> tuple[dict[int, str], str]:
    raw = str(content or '').strip()
    m = _JSON_FENCE_RE.search(raw)
    if m:
        raw = m.group(1).strip()
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MergeExecutionError('AI_INVALID_JSON', f'模型输出不是合法 JSON：{exc}') from exc
    if not isinstance(obj, dict):
        raise MergeExecutionError('AI_INVALID_JSON', '模型输出顶层必须为 JSON 对象。')
    got_path = _normalize_rel_path(str(obj.get('relative_path') or ''))
    if got_path != expected_rel_path:
        raise MergeExecutionError('AI_SCOPE_VIOLATION', f'模型返回路径 `{got_path}` 越出当前冲突文件 `{expected_rel_path}`，已拒绝。')
    res_list = obj.get('resolutions')
    if not isinstance(res_list, list) or len(res_list) != expected_count:
        raise MergeExecutionError('AI_INCOMPLETE_BLOCKS', f'模型返回冲突块数量与实际冲突块（{expected_count} 个）不一致，已拒绝。')
    by_idx: dict[int, str] = {}
    for item in res_list:
        if not isinstance(item, dict):
            raise MergeExecutionError('AI_INVALID_JSON', 'resolutions 条目必须为对象。')
        idx = int(item.get('block_index', -1))
        if idx < 0 or idx >= expected_count or idx in by_idx:
            raise MergeExecutionError('AI_INVALID_BLOCK_INDEX', f'模型返回非法或重复的 block_index：{idx}')
        val = item.get('resolved_text')
        if not isinstance(val, str):
            raise MergeExecutionError('AI_INVALID_JSON', f'block_index={idx} 缺少字符串 resolved_text。')
        by_idx[idx] = val
    summary = redact_sensitive_text(str(obj.get('summary') or '').strip())[:300]
    return by_idx, summary


def generate_ai_conflict_proposal(
    wc_root: str,
    rel_path: str,
    *,
    catalog_loader: Callable[[], dict] | None = None,
    model_resolver: Callable | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> AiConflictProposal:
    """仅在用户主动点击时调用严格内网/本机模型，生成当前单文件纯文本冲突的待确认合并建议。"""
    _ensure_stage3b_enabled()
    norm_rel, abs_p = resolve_safe_wc_path(wc_root, rel_path)
    if not norm_rel or not os.path.isfile(abs_p):
        raise MergeExecutionError('CONFLICT_TARGET_INVALID', f'目标冲突文件不存在或非法：{norm_rel}')

    entry = get_single_path_status_entry(wc_root, norm_rel, cancel_token=cancel_token)
    if entry is None or entry.wc_tree_conflicted or entry.wc_props == 'conflicted' or entry.wc_item != 'conflicted':
        raise MergeExecutionError('NON_TEXT_CONFLICT', f'仅纯文本冲突支持 AI 辅助建议（属性或目录树冲突请人工处理）：{norm_rel}')

    prof, _hosts, _mids, reason = resolve_auto_merge_model(catalog_loader=catalog_loader, resolver=model_resolver)
    if prof is None:
        raise MergeExecutionError('NO_APPROVED_MODEL', reason)
    exp_mid = str(prof.get('id') or '').strip()
    snap_fp = build_model_profile_fingerprint(prof)
    live_prof, live_hosts, live_mids, _ok = verify_live_auto_model_auth(
        expected_model_id=exp_mid,
        expected_profile_snapshot=snap_fp,
        catalog_loader=catalog_loader,
        resolver=model_resolver,
    )

    raw_bytes = open(abs_p, 'rb').read()
    pre_sha = hashlib.sha256(raw_bytes).hexdigest()
    encoding, _lines, _eols, dominant_eol, _eof_nl = _decode_preserve_meta(raw_bytes)
    blocks = _extract_conflict_byte_blocks(raw_bytes)
    if not blocks:
        raise MergeExecutionError('NO_CONFLICT_BLOCKS', f'未在 `{norm_rel}` 中找到可解析的行首冲突块，请转 IDEA 人工处理。')

    is_cfg = is_config_file_path(norm_rel)

    def _safe_decode_redact(chunk: bytes) -> str:
        txt = chunk.decode(encoding, errors='replace')
        if is_cfg:
            return redact_config_diff_lines(txt.splitlines(), relative_path=norm_rel, for_model=True).text
        return redact_model_text(txt).text

    payload = {
        'relative_path': norm_rel,
        'blocks': [
            {
                'block_index': i,
                'target_existing': _safe_decode_redact(mine),
                'common_base': _safe_decode_redact(base),
                'source_incoming': _safe_decode_redact(theirs),
            }
            for i, (_s, _e, mine, base, theirs) in enumerate(blocks)
        ],
    }
    resp = post_strict_readonly_chat(
        live_prof,
        system_prompt=(
            '你是 SVN 代码冲突合并助手。必须优先保留 target_existing（目标测试分支）原有业务逻辑、校验、过滤、调用顺序与环境配置，'
            '仅合理融入 source_incoming 的新增需求。严禁输出任何冲突标记（<<<<<<< / ======= / >>>>>>>），严禁修改其他文件。'
            '请严格返回 JSON：{"relative_path":"<原样路径>","resolutions":[{"block_index":0,"resolved_text":"..."}],"summary":"简短说明"}。'
        ),
        user_payload=json.dumps(payload, ensure_ascii=False),
        allowed_hosts=live_hosts,
        approved_model_ids=live_mids,
        resolver=model_resolver,
        cancel_token=cancel_token,
    )
    by_idx, summary = _parse_ai_conflict_json(
        resp.get('content', ''),
        expected_rel_path=norm_rel,
        expected_count=len(blocks),
    )

    # S3B-3：严格仅替换每个冲突块 `(start, end)` 区间字节；`utf-8-sig` 按块使用纯 `utf-8` 编码避免中间注入非法 BOM。
    # SVN 首行冲突会把 `<<<<<<< .working` 放在字节 0，把目标文件原有 BOM 挪到 `mine` 首行，故一并识别保留。
    preserve_bom = (encoding == 'utf-8-sig') or (
        encoding == 'utf-8'
        and bool(blocks)
        and blocks[0][0] == 0
        and blocks[0][2].startswith(b'\xef\xbb\xbf')
    )
    block_encoding = 'utf-8' if preserve_bom else encoding
    out_parts: list[bytes] = []
    cursor = 0
    for idx, (blk_start, blk_end, _mine, _base, _theirs) in enumerate(blocks):
        out_parts.append(raw_bytes[cursor:blk_start])
        resolved_text = by_idx[idx].replace('\r\n', '\n').replace('\r', '\n')
        if preserve_bom:
            resolved_text = resolved_text.replace('\ufeff', '')
        orig_block_bytes = raw_bytes[blk_start:blk_end]
        block_had_trailing_nl = orig_block_bytes.endswith(b'\n')
        if block_had_trailing_nl and resolved_text and not resolved_text.endswith('\n'):
            resolved_text += '\n'
        elif not block_had_trailing_nl and resolved_text.endswith('\n'):
            resolved_text = resolved_text[:-1]
        if dominant_eol == '\r\n':
            resolved_text = resolved_text.replace('\n', '\r\n')
        try:
            res_bytes = resolved_text.encode(block_encoding)
        except UnicodeEncodeError as exc:
            raise MergeExecutionError(
                'AI_ENCODING_INCOMPATIBLE',
                f'AI 建议包含无法用原文件编码（{encoding}）表示的字符，请转 IDEA 人工处理：{exc}',
            ) from exc
        if preserve_bom and res_bytes.startswith(b'\xef\xbb\xbf'):
            res_bytes = res_bytes[3:]
        # 检查单块替换内容不含行首冲突标记
        for ln_b in res_bytes.split(b'\n'):
            if (
                _LINE_START_CONFLICT_OPEN_RE.match(ln_b)
                or _LINE_START_CONFLICT_BASE_RE.match(ln_b)
                or _LINE_START_CONFLICT_MID_RE.match(ln_b)
                or _LINE_START_CONFLICT_END_RE.match(ln_b)
            ):
                raise MergeExecutionError('AI_LEFTOVER_MARKERS', f'AI 建议第 {idx} 块仍包含行首冲突标记，已拒绝。')
        out_parts.append(res_bytes)
        cursor = blk_end
    out_parts.append(raw_bytes[cursor:])
    proposed_bytes = b''.join(out_parts)
    if preserve_bom:
        if not proposed_bytes.startswith(b'\xef\xbb\xbf'):
            proposed_bytes = b'\xef\xbb\xbf' + proposed_bytes
        if proposed_bytes[3:].find(b'\xef\xbb\xbf') >= 0:
            raise MergeExecutionError('AI_STRAY_BOM', '生成建议中检测到文件内部存在非法 UTF-8 BOM，已拒绝写入。')
    post_sha = hashlib.sha256(proposed_bytes).hexdigest()

    orig_text = raw_bytes.decode(encoding)
    prop_text = proposed_bytes.decode(encoding)
    udiff = ''.join(difflib.unified_diff(
        orig_text.splitlines(keepends=True),
        prop_text.splitlines(keepends=True),
        fromfile=f'a/{norm_rel} (conflicted)',
        tofile=f'b/{norm_rel} (ai-suggested)',
        n=3,
    ))
    return AiConflictProposal(
        relative_path=norm_rel,
        model_name=resp['endpoint'].model,
        proposed_bytes=proposed_bytes,
        unified_diff=udiff,
        summary=summary or '已生成保留目标分支原有逻辑的合并建议，请人工核对后应用。',
        expected_pre_sha256=pre_sha,
        expected_post_sha256=post_sha,
        encoding=encoding,
        dominant_eol=dominant_eol,
        block_count=len(blocks),
    )


def list_unresolved_conflicts_for_batch(
    wc_root: str,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[ConflictResolutionItem, ...]:
    """只读重枚举目标工作副本当前的未解决 SVN 冲突项（供中断/关闭弹窗后重新进入冲突处置）。"""
    wc_snap = get_working_copy_snapshot(wc_root, check_remote=False, cancel_token=cancel_token)
    return tuple(
        _classify_conflict_entry(wc_root, ent, cancel_token=cancel_token)
        for ent in wc_snap.entries
        if ent.has_conflict
    )


def apply_ai_conflict_proposal(
    journal: MergeTaskJournal,
    *,
    proposal: AiConflictProposal,
    user_confirmed: bool,
    batch_id: str = '',
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[str, dict[str, str], MergeTaskJournal]:
    """在用户显式确认后原子写入 AI 建议、执行单文件纯文本 `svn resolve --accept working --depth empty`，
    并在同一独占锁内即时 CAS 更新 `merge_journal.json`。

    返回 `(expected_post_sha256, expected_post_props_sha256, updated_journal)`。
    """
    _ensure_stage3b_enabled()
    if not user_confirmed:
        raise MergeExecutionError('CONFIRMATION_REQUIRED', '必须先人工确认 AI 合并建议后才允许写入目标文件。')
    target_bid = str(batch_id or '').strip()
    if not target_bid:
        paused = [b.batch_id for b in journal.batches if b.status == 'paused_conflict']
        if len(paused) != 1:
            raise MergeExecutionError('PAUSED_BATCH_REQUIRED', '无法唯一定位 paused_conflict 批次，请显式指定 batch_id。')
        target_bid = paused[0]
    norm_rel, abs_p = resolve_safe_wc_path(journal.target_wc_path, proposal.relative_path)
    lock = WorkingCopyTaskLock(journal.target_wc_path, task_id=journal.task_id, tasks_dir=tasks_dir)
    with lock:
        entry = get_single_path_status_entry(journal.target_wc_path, norm_rel, cancel_token=cancel_token)
        if entry is None or entry.wc_tree_conflicted or entry.wc_props == 'conflicted' or entry.wc_item != 'conflicted':
            raise MergeExecutionError('NON_TEXT_CONFLICT', f'目标文件已非纯文本冲突状态，已中止应用：{norm_rel}')
        live_pre, _sz = compute_file_sha256_full(abs_p)
        if live_pre != proposal.expected_pre_sha256:
            raise MergeExecutionError('PRE_IMAGE_DRIFT', f'生成建议后 `{norm_rel}` 已被外部修改，请重新生成或转人工处理。')
        _atomic_write_bytes(abs_p, proposal.proposed_bytes)
        marker_hits = detect_leftover_conflict_markers(abs_p)
        if marker_hits:
            raise MergeExecutionError(
                'LEFTOVER_CONFLICT_MARKERS',
                f'写入后仍检测到行首残留冲突标记（第 {", ".join(str(x) for x in marker_hits[:6])} 行），拒绝执行 resolve。',
            )
        run_guarded_text_conflict_resolve(
            journal.target_wc_path,
            norm_rel,
            cancel_token=cancel_token,
            task_lock=lock,
        )
        live_post, _sz = compute_file_sha256_full(abs_p)
        if live_post != proposal.expected_post_sha256:
            raise MergeExecutionError('POST_IMAGE_MISMATCH', f'`{norm_rel}` 应用后指纹校验不一致，请转人工核查。')
        props_map = capture_wc_all_props_sha256(journal.target_wc_path, cancel_token=cancel_token)
        live_props = dict(sorted(props_map.get(norm_rel, {}).items()))
        updated_journal = record_ai_conflict_file_resolved(
            journal,
            batch_id=target_bid,
            relative_path=norm_rel,
            expected_post_sha256=live_post,
            expected_post_props_sha256=live_props,
            tasks_dir=tasks_dir,
            cancel_token=cancel_token,
        )
        return live_post, live_props, updated_journal


def finalize_batch_after_conflicts(
    journal: MergeTaskJournal,
    *,
    batch_id: str,
    manual_resolved_paths: tuple[str, ...] = (),
    ai_resolved_paths: tuple[str, ...] = (),
    ai_expected_post_sha256: dict[str, str] | None = None,
    ai_expected_post_props_sha256: dict[str, dict[str, str]] | None = None,
    tasks_dir: str | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> MergeTaskJournal:
    """在独占锁保护下调用 CAS 收口函数，将 `paused_conflict` 批次核验晋升为 `completed`。"""
    _ensure_stage3b_enabled()
    with WorkingCopyTaskLock(journal.target_wc_path, task_id=journal.task_id, tasks_dir=tasks_dir):
        return finalize_conflict_batch_completed(
            journal,
            batch_id=batch_id,
            manual_resolved_paths=manual_resolved_paths,
            ai_resolved_paths=ai_resolved_paths,
            expected_post_sha256=ai_expected_post_sha256,
            expected_post_props_sha256=ai_expected_post_props_sha256,
            tasks_dir=tasks_dir,
            cancel_token=cancel_token,
        )
