# -*- coding: utf-8 -*-
"""AI 代码合并中断恢复核查、三类精准回滚预览与执行保护（Stage 3A）。

严格遵循设计定稿第 7 节要求：
- 重启/恢复默认 100% 只读核查，核实原宿主与子 SVN 进程三态（alive/exited/unknown）、活动索引完整性、工作副本真实路径与身份匹配；
- 仅对经已完成/暂停冲突批次明确列入 `actual_changed_paths` 且未污染的路径建立任务归属（失败批次与未落账批次绝不认领）；
- 冲突主文件与其真实 SVN 冲突辅助文件/属性冲突材料（`.prej`）作为原子冲突组核对：任一成员被外部修改或归属不明时，整体降级为 `manual_keep`，禁止主文件 `svn revert` 间接删除受保护材料；
- 预览指纹绑定任务 ID、工作副本真实路径、仓库 UUID、目标 URL、基线版本、任务状态、日志版本号及全部三类条目；
- 人工接管与回滚执行在同一独占锁内重读最新日志并切换状态，接管或已回滚后所有旧预览确认立即失效；损坏日志支持安全只读接管交接；
- 回滚执行前再次核验预览指纹，执行中采用 O(1) 单路径 TOCTOU 复核，一旦发现漂移立即 `break` 停机并持久化已完成/剩余项；结束后对照首次写前快照逐项核验存在性、节点类型、修订号、内容与属性指纹。
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from tools.code_merge.journal import (
    BatchJournalRecord,
    ConflictMetadataError,
    JournalIntegrityError,
    JournalPersistenceError,
    MergeTaskJournal,
    PathStateSnapshot,
    RollbackJournalRecord,
    _normalize_rel_path,
    batch_affected_by_live_conflicts,
    batch_has_unresolved_conflict,
    capture_path_snapshot,
    capture_single_path_snapshot,
    capture_wc_all_props_sha256,
    compute_file_sha256_full,
    find_latest_task_id_for_wc,
    is_batch_verified_completed,
    load_task_journal,
    sanitize_journal_summary,
    save_task_journal,
)
from tools.code_merge.models import SvnStatusEntry, SvnWorkingCopySnapshot
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    canonical_svn_url,
    get_path_conflict_aux_files,
    get_working_copy_snapshot,
)
from tools.code_merge.svn_write_guard import (
    TaskLockInfo,
    WorkingCopyLockError,
    WorkingCopyTaskLock,
    inspect_lock_owner_state,
    normalize_wc_key,
    read_wc_lock,
    resolve_safe_wc_path,
    run_guarded_nonrecursive_revert,
)

# Stage 3A 中合并执行引擎（Stage 3B）尚未开放；恢复报告始终显式标明只读核查边界
STAGE3B_EXECUTION_ENABLED = False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@dataclass(frozen=True)
class RollbackPreviewItem:
    """回滚预览中的单路径分类条目。"""

    relative_path: str
    category: str  # 'revertible' | 'manual_keep' | 'forbidden'
    reason: str
    action_plan: str  # 'svn_revert_empty' | 'svn_revert_and_unlink_added_file' | 'svn_revert_and_rmdir_added_dir' | 'unlink_created_aux' | 'keep_for_manual' | 'forbidden'
    node_kind: str  # 'file' | 'dir' | 'missing'
    wc_item: str
    wc_props: str
    live_wc_revision: int | None = None
    live_wc_copied: bool = False
    live_wc_switched: bool = False
    live_wc_tree_conflicted: bool = False
    live_moved_from: str = ''
    live_moved_to: str = ''
    live_content_sha256: str = ''
    live_props_sha256: dict[str, str] = field(default_factory=dict)
    recorded_batch_id: str = ''
    recorded_revisions: tuple[int, ...] = ()
    manual_guidance: str = ''
    conflict_aux_paths: tuple[str, ...] = ()
    conflict_parent_path: str | None = None


@dataclass(frozen=True)
class RollbackPreview:
    """精准回滚三类预览结果（绑定任务身份、工作副本真实路径、日志代次与全部实时指纹）。"""

    task_id: str
    wc_path: str
    baseline_wc_revision: int
    preview_fingerprint: str
    generated_at: str
    journal_revision: int = 1
    revertible_items: tuple[RollbackPreviewItem, ...] = ()
    manual_keep_items: tuple[RollbackPreviewItem, ...] = ()
    forbidden_items: tuple[RollbackPreviewItem, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    can_execute: bool = False

    @property
    def all_items(self) -> tuple[RollbackPreviewItem, ...]:
        return (*self.revertible_items, *self.manual_keep_items, *self.forbidden_items)


@dataclass(frozen=True)
class RollbackExecutionResult:
    """精准回滚执行与基线后验结果。"""

    task_id: str
    rollback_id: str
    status: str  # 'completed' | 'partial_completed' | 'aborted_drift' | 'blocked' | 'failed'
    reverted_paths: tuple[str, ...] = ()
    skipped_paths: tuple[str, ...] = ()
    preserved_manual_paths: tuple[str, ...] = ()
    preserved_forbidden_paths: tuple[str, ...] = ()
    failed_paths: dict[str, str] = field(default_factory=dict)
    unrestored_items: tuple[str, ...] = ()
    summary: str = ''
    journal: MergeTaskJournal | None = None


@dataclass(frozen=True)
class TaskRecoveryReport:
    """重启/恢复时的只读任务现场核查报告。"""

    wc_path: str
    has_task: bool
    task_id: str = ''
    task_state: str = ''
    journal_corrupted: bool = False
    index_corrupted: bool = False
    original_process_alive: bool = False
    lock_owner_state: str = 'none'  # 'none' | 'alive' | 'exited' | 'unknown' | 'corrupted'
    lock_info: TaskLockInfo | None = None
    lock_status_message: str = ''
    completed_revisions: tuple[int, ...] = ()
    in_flight_revisions: tuple[int, ...] = ()
    remaining_revisions: tuple[int, ...] = ()
    has_unrecorded_batch: bool = False
    has_failed_or_conflict_batch: bool = False
    has_interrupted_rollback: bool = False
    can_resume: bool = False
    resume_disabled_reason: str = ''
    can_rollback: bool = False
    rollback_disabled_reason: str = ''
    can_manual_takeover: bool = False
    manual_takeover_disabled_reason: str = ''
    rollback_preview: RollbackPreview | None = None
    diagnostics: tuple[str, ...] = ()
    journal: MergeTaskJournal | None = None


@dataclass(frozen=True)
class ManualTakeoverResult:
    """人工接管结果与现场交接清单（同时支持损坏日志下的只读交接）。"""

    task_id: str
    succeeded: bool
    message: str
    corrupted_journal: bool = False
    dirty_paths: tuple[str, ...] = ()
    conflict_paths: tuple[str, ...] = ()
    completed_revisions: tuple[int, ...] = ()
    unrecorded_batch_ids: tuple[str, ...] = ()
    journal: MergeTaskJournal | None = None


def _compute_preview_fingerprint(
    journal: MergeTaskJournal,
    wc_realpath: str,
    baseline_rev: int,
    repo_uuid: str,
    target_url: str,
    items: list[RollbackPreviewItem],
) -> str:
    canonical = {
        'task_id': journal.task_id,
        'journal_revision': int(journal.journal_revision),
        'task_state': journal.task_state,
        'wc_key': normalize_wc_key(wc_realpath),
        'repo_uuid': repo_uuid,
        'target_url': canonical_svn_url(target_url),
        'baseline_rev': int(baseline_rev),
        'items': [
            {
                'p': it.relative_path,
                'cat': it.category,
                'act': it.action_plan,
                'kind': it.node_kind,
                'item': it.wc_item,
                'props': it.wc_props,
                'rev': it.live_wc_revision,
                'copied': it.live_wc_copied,
                'switched': it.live_wc_switched,
                'tree_c': it.live_wc_tree_conflicted,
                'mf': it.live_moved_from,
                'mt': it.live_moved_to,
                'sha': it.live_content_sha256,
                'psha': sorted(it.live_props_sha256.items()),
                'aux': list(it.conflict_aux_paths),
                'cparent': it.conflict_parent_path,
            }
            for it in sorted(items, key=lambda x: x.relative_path)
        ],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _is_dirty_status_entry(entry: SvnStatusEntry | None) -> bool:
    if entry is None:
        return False
    if entry.has_conflict or entry.wc_copied or entry.moved_from or entry.moved_to:
        return True
    if entry.wc_item in ('modified', 'added', 'deleted', 'replaced', 'missing', 'obstructed', 'unversioned', 'conflicted'):
        return True
    if entry.wc_props in ('modified', 'conflicted'):
        return True
    return False


def _collect_recorded_path_attribution(
    journal: MergeTaskJournal,
) -> tuple[
    dict[str, tuple[BatchJournalRecord, PathStateSnapshot]],
    dict[str, PathStateSnapshot],
    dict[str, tuple[BatchJournalRecord, str]],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
]:
    """严格汇总预写日志中所有路径的归属记录（P0-01 / P0-A / P0-B 零误认领原则）。

    返回：
    - `latest_recorded_post`: rel_path -> (最新已落账非失败批次, post_batch_snapshot)，仅包含明确在 `actual_changed_paths`、有独立写后证据、未污染且尚未在历史回滚中被撤销的路径；
    - `earliest_pre_snap`: rel_path -> 该路径在任务中最早的可信写前快照（用于核对基线存在性、内容、修订号与后验）；
    - `created_unv_map`: rel_path -> (批次, sha256)，仅来自已完成/暂停冲突批次、经独立指纹核验且尚未被撤销的冲突辅助文件；
    - `unrecorded_or_failed_paths`: 未落账批次或失败批次涉及的路径集合；
    - `contaminated_paths`: 批次落账时写后指纹与独立预期不符的路径集合；
    - `unverified_paths`: 批次落账时缺少写前快照或独立写后内容/属性/辅助材料预期指纹证据的路径集合；
    - `all_batch_touched_paths`: 所有批次声明变更过的路径集合；
    - `already_reverted_paths`: 历次持久化回滚记录中已经成功撤销过的路径集合（P0-B：绝不再沿用原合并归属）。
    """
    latest_recorded_post: dict[str, tuple[BatchJournalRecord, PathStateSnapshot]] = {}
    earliest_pre_snap: dict[str, PathStateSnapshot] = {}
    created_unv_map: dict[str, tuple[BatchJournalRecord, str]] = {}
    unrecorded_or_failed_paths: set[str] = set()
    contaminated_paths: set[str] = set()
    unverified_paths: set[str] = set()
    all_batch_touched_paths: set[str] = set()
    already_reverted_paths: set[str] = set()

    for rb in journal.rollback_records:
        already_reverted_paths.update(rb.reverted_paths)

    for batch in journal.batches:
        for p, pre_s in batch.pre_batch_snapshots.items():
            if p not in earliest_pre_snap:
                earliest_pre_snap[p] = pre_s

        if batch.status in ('intent_logged', 'executing', 'interrupted_unknown', 'failed'):
            unrecorded_or_failed_paths.update(batch.intended_paths)
            unrecorded_or_failed_paths.update(batch.actual_changed_paths)
            unrecorded_or_failed_paths.update(batch.pre_batch_snapshots.keys())
            continue

        batch_contam = set(batch.contaminated_paths)
        batch_unver = set(batch.unverified_paths) | set(batch.unverified_unversioned_paths)
        contaminated_paths.update(batch_contam)
        unverified_paths.update(batch_unver)
        batch_untrusted = batch_contam | batch_unver

        for p in batch.actual_changed_paths:
            all_batch_touched_paths.add(p)
            if p in batch_untrusted or p in already_reverted_paths:
                continue
            post_snap = batch.post_batch_snapshots.get(p)
            if post_snap is None:
                continue
            # 对根目录 `""` 额外核验：仅当其属性相对本批写前确实发生变化才认领根目录属性归属
            if p == '':
                pre_root = batch.pre_batch_snapshots.get('')
                if pre_root is not None and post_snap.props_sha256 == pre_root.props_sha256:
                    continue
            latest_recorded_post[p] = (batch, post_snap)

        for u_rel, u_sha in batch.created_unversioned_paths.items():
            if u_rel in batch_untrusted or u_rel in already_reverted_paths:
                continue
            created_unv_map[u_rel] = (batch, u_sha)

    return (
        latest_recorded_post,
        earliest_pre_snap,
        created_unv_map,
        unrecorded_or_failed_paths,
        contaminated_paths,
        unverified_paths,
        all_batch_touched_paths,
        already_reverted_paths,
    )


def _collect_manual_resolved_paths(journal: MergeTaskJournal) -> set[str]:
    """汇总所有曾由人工在 IDEA/外部工具中解决冲突的路径（回滚时强制归入 manual_keep，严禁自动 revert）。"""
    resolved: set[str] = set()
    for batch in journal.batches:
        resolved.update(batch.manual_resolved_paths)
    return resolved


def _matches_baseline_clean(
    rel_path: str,
    live_snap: PathStateSnapshot,
    baseline_wc_rev: int,
    baseline_props_map: dict[str, dict[str, str]],
    baseline_unv: set[str],
    earliest_pre: PathStateSnapshot | None,
) -> bool:
    """严格判断单个路径当前是否与干净合并基线完全一致（绝不把已提交删除的 `none` 误判为干净！）。"""
    if live_snap.wc_copied or live_snap.wc_switched or live_snap.wc_tree_conflicted:
        return False
    if live_snap.moved_from or live_snap.moved_to:
        return False
    if rel_path in baseline_unv and live_snap.wc_item == 'unversioned':
        return True

    # 若写前快照证明该路径原本存在于基线，则必须仍然存在、类型与内容完全一致、wc_item == 'normal' 且修订号未变！
    if earliest_pre is not None:
        if earliest_pre.exists:
            if not live_snap.exists or live_snap.node_kind != earliest_pre.node_kind:
                return False
            if live_snap.wc_item != 'normal' or live_snap.wc_props not in ('none', 'normal'):
                return False
            if live_snap.node_kind == 'file' and earliest_pre.content_sha256 and live_snap.content_sha256 != earliest_pre.content_sha256:
                return False
            if live_snap.wc_revision is not None and live_snap.wc_revision != baseline_wc_rev:
                return False
            return live_snap.props_sha256 == baseline_props_map.get(rel_path, {})
        else:
            # 写前本不存在的路径（如本任务新增文件）：只有当前确实不存在且 wc_item == 'none' 才算已恢复基线
            return (not live_snap.exists) and live_snap.wc_item == 'none'

    if live_snap.wc_item == 'normal' and live_snap.wc_props in ('none', 'normal'):
        if live_snap.wc_revision is not None and live_snap.wc_revision != baseline_wc_rev:
            return False
        return live_snap.props_sha256 == baseline_props_map.get(rel_path, {})
    return False


def build_rollback_preview(
    journal: MergeTaskJournal,
    *,
    expected_wc_path: str = '',
    tasks_dir: str | None = None,
    wc_snapshot: SvnWorkingCopySnapshot | None = None,
    all_props_sha256: dict[str, dict[str, str]] | None = None,
    process_liveness_checker=None,
    ignore_lock_nonce: str = '',
    cancel_token: SvnCancelToken | None = None,
) -> RollbackPreview:
    """只读生成三类精准回滚预览（可精准撤销 / 保留现场交人工 / 禁止自动撤销）。"""
    abs_wc = os.path.realpath(os.path.abspath(journal.target_wc_path))
    blocking: list[str] = []

    # P0-03：核验调用入口目录、日志目录、基线目录三者真实路径完全一致
    if expected_wc_path and normalize_wc_key(expected_wc_path) != normalize_wc_key(abs_wc):
        blocking.append(
            f'请求核查的工作副本目录（{expected_wc_path}）与任务日志登记目录（{journal.target_wc_path}）不一致，禁止回滚。'
        )
    if journal.baseline is not None and normalize_wc_key(journal.baseline.wc_path) != normalize_wc_key(abs_wc):
        blocking.append('任务日志目标目录与合并基准目录不一致，禁止回滚。')

    # P1-04：已人工接管或已完整回滚的任务不得再发起自动回滚
    if journal.task_state == 'manual_takeover':
        blocking.append('当前任务已正式转交人工接管，禁止再执行自动回滚。')
    elif journal.task_state == 'rolled_back':
        blocking.append('当前任务已完成回滚并关闭，禁止将后续修改再次归属为本任务并自动撤销。')
    elif journal.task_state == 'aborted':
        blocking.append('当前任务已中止关闭，禁止自动回滚。')

    # 1. 核验独占锁与原宿主/子 SVN 进程三态（alive / unknown 均阻断！）
    lock_info, lock_corrupt = read_wc_lock(abs_wc, tasks_dir=tasks_dir)
    if lock_corrupt:
        blocking.append(f'任务锁文件损坏：{lock_corrupt}')
    elif lock_info is not None:
        if not (ignore_lock_nonce and lock_info.lock_nonce == ignore_lock_nonce):
            owner_state, reason = inspect_lock_owner_state(lock_info, process_state_checker=process_liveness_checker)
            if owner_state == 'alive':
                blocking.append(f'原合并/回滚操作仍在运行（{reason}），禁止并行回滚。')
            elif owner_state == 'unknown':
                blocking.append(f'无法确认原持锁进程状态（{reason}），已按安全原则禁止自动回滚。')

    # 2. 核验干净恢复基准存在
    baseline = journal.baseline
    if baseline is None:
        blocking.append('任务日志缺少合并前干净恢复基准，禁止自动回滚。')
        return RollbackPreview(
            task_id=journal.task_id,
            wc_path=abs_wc,
            baseline_wc_revision=0,
            preview_fingerprint=_compute_preview_fingerprint(journal, abs_wc, 0, '', '', []),
            generated_at=_utc_now_iso(),
            journal_revision=journal.journal_revision,
            blocking_reasons=tuple(blocking),
            can_execute=False,
        )

    # 3. 核验工作副本真实身份匹配
    live_wc = wc_snapshot or get_working_copy_snapshot(abs_wc, check_remote=False, cancel_token=cancel_token)
    live_props = all_props_sha256 if all_props_sha256 is not None else capture_wc_all_props_sha256(abs_wc, cancel_token=cancel_token)
    if live_wc.info.repo_uuid != baseline.repo_uuid:
        blocking.append('目标工作副本仓库 UUID 已变化，与合并基准不一致，禁止自动回滚。')
    if canonical_svn_url(live_wc.info.url) != canonical_svn_url(baseline.target_url):
        blocking.append('目标工作副本分支地址已切换，与合并基准不一致，禁止自动回滚。')
    if not live_wc.is_wc_root:
        blocking.append('目标目录不再是 SVN 工作副本根目录，禁止自动回滚。')
    if live_wc.has_incomplete:
        blocking.append('目标工作副本存在稀疏/不完整检出，禁止自动回滚。')

    (
        latest_recorded_post,
        earliest_pre_snap,
        created_unv_map,
        unrecorded_or_failed_paths,
        contaminated_paths,
        unverified_paths,
        all_batch_touched,
        already_reverted_paths,
    ) = _collect_recorded_path_attribution(journal)
    manual_resolved_paths = _collect_manual_resolved_paths(journal)
    unconfirmed_rollback_paths = _collect_unconfirmed_rollback_paths(journal) - already_reverted_paths

    status_by_path = {_normalize_rel_path(e.path): e for e in live_wc.entries}
    baseline_unv = set(baseline.unversioned_paths_at_start)

    candidate_paths: set[str] = set()
    for rel_p, entry in status_by_path.items():
        rev_drifted = (
            not entry.wc_copied
            and entry.wc_item not in ('added', 'unversioned', 'ignored', 'external', 'none')
            and entry.wc_revision is not None
            and entry.wc_revision > 0
            and entry.wc_revision != baseline.wc_revision
        )
        if _is_dirty_status_entry(entry) or entry.wc_switched or rev_drifted:
            candidate_paths.add(rel_p)
    for rel_p in set(live_props.keys()) | set(baseline.tracked_props_sha256.keys()):
        if live_props.get(rel_p, {}) != baseline.tracked_props_sha256.get(rel_p, {}):
            candidate_paths.add(rel_p)
    candidate_paths.update(all_batch_touched)
    candidate_paths.update(created_unv_map.keys())
    candidate_paths.update(unrecorded_or_failed_paths)

    revertible: list[RollbackPreviewItem] = []
    manual_keep: list[RollbackPreviewItem] = []
    forbidden: list[RollbackPreviewItem] = []

    # P0-A：先从预写日志预建全部冲突组关系，再叠加实时冲突元数据！
    # 即使后续主文件冲突元数据查询失败触发 `ConflictMetadataError`，预建的组关系也确保整组（含所有辅助材料）一起降级为 manual_keep！
    conflict_groups: dict[str, set[str]] = {}
    for batch in journal.batches:
        for p_k, ps in batch.post_batch_snapshots.items():
            if ps.conflict_aux_paths:
                conflict_groups.setdefault(p_k, set()).update(ps.conflict_aux_paths)
    wc_root_changed_rev = live_wc.info.revision != baseline.wc_revision

    for rel_p in sorted(candidate_paths):
        entry = status_by_path.get(rel_p)
        try:
            live_snap = capture_path_snapshot(
                abs_wc,
                rel_p,
                wc_snapshot=live_wc,
                all_props_sha256=live_props,
                cancel_token=cancel_token,
            )
        except ConflictMetadataError as exc:
            # P0-02：SVN 冲突元数据读取失败或不完整 -> fail-closed 保留人工处理，严禁独立撤销主文件！
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason=f'无法完整核实 SVN 冲突辅助材料元数据，已按安全原则保留现场交人工处理：{sanitize_journal_summary(str(exc))}',
                action_plan='keep_for_manual',
                node_kind='file',
                wc_item=entry.wc_item if entry else 'conflicted',
                wc_props=entry.wc_props if entry else 'none',
                live_wc_revision=entry.wc_revision if entry else None,
                manual_guidance='请人工核实该冲突文件及其冲突辅助/属性冲突材料后再决定是否还原。',
            ))
            continue
        except CodeMergeSvnError as exc:
            # 符号链接/NTFS 目录联接或非法路径 -> 禁止自动撤销！
            forbidden.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='forbidden',
                reason=f'路径边界安全校验未通过（疑似符号链接/目录联接或越界路径），禁止自动撤销：{sanitize_journal_summary(str(exc))}',
                action_plan='forbidden',
                node_kind='missing',
                wc_item=entry.wc_item if entry else 'none',
                wc_props=entry.wc_props if entry else 'none',
                manual_guidance='请人工核实该路径是否指向工作副本外部目录。',
            ))
            continue

        # 叠加主路径关联的实时冲突辅助文件，供后续原子冲突组保护使用
        if live_snap.conflict_aux_paths:
            conflict_groups.setdefault(rel_p, set()).update(live_snap.conflict_aux_paths)

        # 任务开始前原本就存在的未跟踪用户文件：绝不触碰
        if rel_p in baseline_unv and live_snap.wc_item == 'unversioned' and rel_p not in all_batch_touched:
            continue

        earliest_pre = earliest_pre_snap.get(rel_p)

        # P1-02：已提交的删除（基线原有文件如今在工作副本与 SVN 状态中均彻底消失 `none`）-> forbidden！
        if (
            rel_p in all_batch_touched
            and earliest_pre is not None
            and earliest_pre.exists
            and not live_snap.exists
            and live_snap.wc_item == 'none'
        ):
            rec_pair = latest_recorded_post.get(rel_p)
            forbidden.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='forbidden',
                reason='基线原有文件当前在工作副本与 SVN 状态中均已不存在，疑似删除已提交或被外部更新移除，禁止自动撤销。',
                action_plan='forbidden',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                recorded_batch_id=rec_pair[0].batch_id if rec_pair else '',
                recorded_revisions=rec_pair[0].source_revisions if rec_pair else (),
                manual_guidance='若删除操作已提交至远端分支，请通过规范的 SVN 反向合并恢复，勿在本地强行操作。',
            ))
            continue

        # P1-02：曾被本任务修改的路径，当前基线修订号已变化（前进表示已提交/外部更新，退回表示被外部回滚至旧版）-> forbidden！
        # 注意：未提交的普通 `svn add` 在 SVN 1.14 中 `wc_revision` 为 `-1`（SVN_INVALID_REVNUM），尚未有 BASE 版本，不视为版本漂移。
        is_uncommitted_add = live_snap.wc_item == 'added' and (
            live_snap.wc_revision is None or live_snap.wc_revision <= 0
        )
        if rel_p in all_batch_touched and not live_snap.wc_copied and not is_uncommitted_add:
            if (
                (live_snap.wc_revision is not None and live_snap.wc_revision != baseline.wc_revision)
                or (wc_root_changed_rev and live_snap.wc_item == 'normal' and live_snap.wc_props in ('none', 'normal'))
            ):
                rec_pair = latest_recorded_post.get(rel_p)
                forbidden.append(RollbackPreviewItem(
                    relative_path=rel_p,
                    category='forbidden',
                    reason=(
                        f'路径工作副本基线版本已变为 r{live_snap.wc_revision or live_wc.info.revision}'
                        f'（与合并基线 r{baseline.wc_revision} 不一致），疑似已提交或已外部更新/切版，禁止自动撤销。'
                    ),
                    action_plan='forbidden',
                    node_kind=live_snap.node_kind,
                    wc_item=live_snap.wc_item,
                    wc_props=live_snap.wc_props,
                    live_wc_revision=live_snap.wc_revision,
                    live_content_sha256=live_snap.content_sha256,
                    live_props_sha256=live_snap.props_sha256,
                    recorded_batch_id=rec_pair[0].batch_id if rec_pair else '',
                    recorded_revisions=rec_pair[0].source_revisions if rec_pair else (),
                    manual_guidance='如已提交或同步同事更新，禁止自动撤销，请手工核对差异。',
                ))
                continue

        # 已恢复至与合并基线严格一致的路径不再需要回滚
        if _matches_baseline_clean(
            rel_p, live_snap, baseline.wc_revision, baseline.tracked_props_sha256, baseline_unv, earliest_pre
        ):
            continue

        # 禁止类：树冲突 / switched / external / move 配对 / 修订号偏离基线
        if live_snap.wc_tree_conflicted:
            forbidden.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='forbidden',
                reason='路径存在 SVN 目录树冲突，无法安全自动分离还原，禁止自动撤销。',
                action_plan='forbidden',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_tree_conflicted=True,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请在 IDEA / TortoiseSVN 中核实目录树冲突后再手工处理。',
            ))
            continue

        if live_snap.moved_from or live_snap.moved_to:
            forbidden.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='forbidden',
                reason=(
                    f'路径涉及 SVN 移动（move）配对操作（moved_from={live_snap.moved_from or "无"}，'
                    f'moved_to={live_snap.moved_to or "无"}），单路径 `--depth empty` 无法安全拆撤移动两端，禁止自动撤销。'
                ),
                action_plan='forbidden',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_moved_from=live_snap.moved_from,
                live_moved_to=live_snap.moved_to,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请在 IDEA / TortoiseSVN 中同时核对移动的源端与目标端后手工还原。',
            ))
            continue

        if live_snap.wc_switched or (entry is not None and entry.wc_item == 'external'):
            forbidden.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='forbidden',
                reason='路径为已切换分支（switched）或外部引用（external），禁止自动撤销。',
                action_plan='forbidden',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_switched=live_snap.wc_switched,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请人工核实该目录归属后手动处理。',
            ))
            continue

        if (
            not live_snap.wc_copied
            and not is_uncommitted_add
            and live_snap.wc_revision is not None
            and live_snap.wc_revision != baseline.wc_revision
        ):
            forbidden.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='forbidden',
                reason=(
                    f'路径当前基线版本 r{live_snap.wc_revision} 与合并前基线 r{baseline.wc_revision} 不一致'
                    '（含同事更新、已提交或外部切版），禁止自动撤销。'
                ),
                action_plan='forbidden',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请保留已同步更新或已提交记录，手工核对差异。',
            ))
            continue

        # 保留现场类：P0-B 已在先前精准回滚中成功还原的路径，若再次出现修改（即使内容与原合并结果完全一致）视为人工恢复/外部保存，绝不再自动撤销！
        if rel_p in already_reverted_paths:
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='该路径已在先前精准回滚进度中成功还原，当前再次出现的修改视为人工恢复或外部保存（即使内容与原合并结果一致），绝不再自动撤销，已保留现场交人工处理。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_copied=live_snap.wc_copied,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请核实您在回滚中断后手动恢复或重新保存的代码，系统不会对其再次执行自动撤销。',
            ))
            continue

        # 保留现场类：P0-B 上次回滚在当前路径/冲突组执行途中中断（结果尚未确认），绝不再次自动撤销！
        if rel_p in unconfirmed_rollback_paths:
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='上次精准回滚在此路径（或所属冲突组）执行途中中断或失败，撤销结果尚未确认，已按安全原则保留现场交人工核实，绝不再自动撤销。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_copied=live_snap.wc_copied,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请先在 IDEA / TortoiseSVN 中核实该文件（及冲突材料）的当前内容，系统不会对其执行第二次自动撤销。',
            ))
            continue

        # 保留现场类：批次落账时已标记外部污染的路径
        if rel_p in contaminated_paths:
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='该路径在合并批次落账核验时与独立写后内容或属性预期指纹不符（疑似并发外部保存或额外属性变更），保留现场交人工处理。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='系统已自动保留该文件现场，请在 IDEA 中核对您的手改内容。',
            ))
            continue

        # 保留现场类：批次落账时缺少可信写前快照或独立写后内容/属性预期指纹证据的路径（P0-01）
        if rel_p in unverified_paths:
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='该路径缺少可信写前快照或独立写后内容/属性预期指纹证据，无法排除落账前的并发人工修改，保留现场交人工处理。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='系统未对该路径建立自动撤销归属，请在 IDEA / TortoiseSVN 中核实后手工处理。',
            ))
            continue

        # 保留现场类：涉及未落账或失败批次的路径
        if rel_p in unrecorded_or_failed_paths:
            rec_pair = latest_recorded_post.get(rel_p)
            unchanged_since_completed = (
                rec_pair is not None
                and live_snap.exists == rec_pair[1].exists
                and live_snap.node_kind == rec_pair[1].node_kind
                and live_snap.content_sha256 == rec_pair[1].content_sha256
                and live_snap.props_sha256 == rec_pair[1].props_sha256
                and live_snap.wc_item == rec_pair[1].wc_item
                and live_snap.wc_props == rec_pair[1].wc_props
                and live_snap.wc_copied == rec_pair[1].wc_copied
            )
            if not unchanged_since_completed:
                manual_keep.append(RollbackPreviewItem(
                    relative_path=rel_p,
                    category='manual_keep',
                    reason='该路径涉及未落账或失败的合并批次，操作结果归属不明，保留现场交人工处理（禁止强制覆盖）。',
                    action_plan='keep_for_manual',
                    node_kind=live_snap.node_kind,
                    wc_item=live_snap.wc_item,
                    wc_props=live_snap.wc_props,
                    live_wc_revision=live_snap.wc_revision,
                    live_content_sha256=live_snap.content_sha256,
                    live_props_sha256=live_snap.props_sha256,
                    manual_guidance='请通过 `svn status` / `svn diff` 核实实际变更后再决定是否手动还原。',
                ))
                continue

        # 未跟踪路径（仅当由本任务经真实冲突元数据或显式登记新建且指纹完全吻合才可清理）
        if live_snap.wc_item == 'unversioned':
            if rel_p in created_unv_map:
                batch_u, rec_sha = created_unv_map[rel_p]
                if live_snap.node_kind == 'file' and live_snap.content_sha256 == rec_sha and len(rec_sha) == 64:
                    revertible.append(RollbackPreviewItem(
                        relative_path=rel_p,
                        category='revertible',
                        reason=f'归属批次 {batch_u.batch_id} 生成的冲突辅助材料，内容指纹完全一致，可安全清理。',
                        action_plan='unlink_created_aux',
                        node_kind=live_snap.node_kind,
                        wc_item=live_snap.wc_item,
                        wc_props=live_snap.wc_props,
                        live_wc_revision=live_snap.wc_revision,
                        live_content_sha256=live_snap.content_sha256,
                        live_props_sha256=live_snap.props_sha256,
                        recorded_batch_id=batch_u.batch_id,
                        recorded_revisions=batch_u.source_revisions,
                    ))
                else:
                    manual_keep.append(RollbackPreviewItem(
                        relative_path=rel_p,
                        category='manual_keep',
                        reason='该冲突辅助/属性冲突材料在记录后被人工修改或缺少指纹，保留现场交人工处理（禁止直接或间接删除）。',
                        action_plan='keep_for_manual',
                        node_kind=live_snap.node_kind,
                        wc_item=live_snap.wc_item,
                        wc_props=live_snap.wc_props,
                        live_wc_revision=live_snap.wc_revision,
                        live_content_sha256=live_snap.content_sha256,
                        live_props_sha256=live_snap.props_sha256,
                        recorded_batch_id=batch_u.batch_id,
                        recorded_revisions=batch_u.source_revisions,
                        manual_guidance='请人工核实该冲突材料后再自行决定是否清理。',
                    ))
            else:
                manual_keep.append(RollbackPreviewItem(
                    relative_path=rel_p,
                    category='manual_keep',
                    reason='未知未跟踪文件/目录（非本次合并任务创建），严禁自动清理，保留现场交人工处理。',
                    action_plan='keep_for_manual',
                    node_kind=live_snap.node_kind,
                    wc_item=live_snap.wc_item,
                    wc_props=live_snap.wc_props,
                    live_wc_revision=live_snap.wc_revision,
                    live_content_sha256=live_snap.content_sha256,
                    live_props_sha256=live_snap.props_sha256,
                    manual_guidance='该文件可能由 IDEA 或人工新建，系统已自动保护。',
                ))
            continue

        # Stage 3B：人工在 IDEA/外部工具解决过冲突的文件，即使指纹匹配写后快照也强制保留现场交人工（禁止自动 revert 覆盖！）
        if rel_p in manual_resolved_paths:
            rec_pair = latest_recorded_post.get(rel_p)
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='该文件冲突曾由人工在 IDEA/外部工具中解决，回滚时严格保留人工解冲代码，禁止自动 svn revert 覆盖。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_copied=live_snap.wc_copied,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                recorded_batch_id=rec_pair[0].batch_id if rec_pair else '',
                recorded_revisions=rec_pair[0].source_revisions if rec_pair else (),
                manual_guidance='如确实需要撤销人工解冲改动，请在 IDEA 中手工比对并处理。',
            ))
            continue

        # 已跟踪路径：必须有已完成/暂停冲突批次在 `actual_changed_paths` 中明确登记的写后快照
        rec_pair = latest_recorded_post.get(rel_p)
        if rec_pair is None:
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='工作副本存在任务外修改（未在任何已完成批次的实际变更清单中登记），疑似 IDEA 或外部手工保存，保留现场交人工处理。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_copied=live_snap.wc_copied,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                manual_guidance='请人工核对该外部修改，切勿通过整目录还原覆盖。',
            ))
            continue

        batch_rec, post_snap = rec_pair
        if post_snap.exists and post_snap.node_kind == 'file' and len(post_snap.content_sha256) != 64:
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='预写日志缺少该文件的完整 64 位 SHA-256 指纹，归属无法核实，保留现场交人工处理。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                recorded_batch_id=batch_rec.batch_id,
                recorded_revisions=batch_rec.source_revisions,
                manual_guidance='请手工比对差异后自行处理。',
            ))
            continue

        content_match = (
            live_snap.exists == post_snap.exists
            and live_snap.node_kind == post_snap.node_kind
            and live_snap.content_sha256 == post_snap.content_sha256
        )
        props_match = live_snap.props_sha256 == post_snap.props_sha256
        status_match = (
            live_snap.wc_item == post_snap.wc_item
            and live_snap.wc_props == post_snap.wc_props
            and live_snap.wc_copied == post_snap.wc_copied
        )
        if not (content_match and props_match and status_match):
            drift_parts: list[str] = []
            if not content_match:
                drift_parts.append('文件内容已在合并后发生外部修改（如 IDEA 保存）')
            if not props_match:
                drift_parts.append('SVN 属性已在合并后发生外部变更')
            if not status_match:
                drift_parts.append(f'SVN 状态由 {post_snap.wc_item}/{post_snap.wc_props} 变为 {live_snap.wc_item}/{live_snap.wc_props}')
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason=f'{"；".join(drift_parts)}，保留现场交人工处理（禁止强制覆盖）。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_copied=live_snap.wc_copied,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                recorded_batch_id=batch_rec.batch_id,
                recorded_revisions=batch_rec.source_revisions,
                manual_guidance='系统已自动保留您的手工修改，请在 IDEA 中核实差异。',
            ))
            continue

        # 确定精确单路径动作计划
        if live_snap.wc_item == 'added' and live_snap.node_kind == 'file':
            action_plan = 'svn_revert_and_unlink_added_file'
            reason = f'归属批次 {batch_rec.batch_id} 新增文件（r{",".join(str(r) for r in batch_rec.source_revisions)}），内容与属性指纹完全一致，可精准取消调度并移除。'
        elif live_snap.wc_item == 'added' and live_snap.node_kind == 'dir':
            abs_dir = os.path.abspath(os.path.join(abs_wc, *rel_p.split('/'))) if rel_p else abs_wc
            if live_snap.wc_copied and os.path.isdir(abs_dir) and os.listdir(abs_dir):
                manual_keep.append(RollbackPreviewItem(
                    relative_path=rel_p,
                    category='manual_keep',
                    reason='该目录为 SVN 合并带历史复制引入的非空目录子树，不支持单路径 `--depth empty` 拆撤；为严守禁止递归还原原则，已保留现场交人工处理。',
                    action_plan='keep_for_manual',
                    node_kind=live_snap.node_kind,
                    wc_item=live_snap.wc_item,
                    wc_props=live_snap.wc_props,
                    live_wc_revision=live_snap.wc_revision,
                    live_wc_copied=True,
                    live_content_sha256=live_snap.content_sha256,
                    live_props_sha256=live_snap.props_sha256,
                    recorded_batch_id=batch_rec.batch_id,
                    recorded_revisions=batch_rec.source_revisions,
                    manual_guidance='请在核实目录内无外部文件后，在 IDEA / TortoiseSVN 中手工还原该复制目录。',
                ))
                continue
            action_plan = 'svn_revert_and_rmdir_added_dir'
            reason = f'归属批次 {batch_rec.batch_id} 新增目录，可精准取消调度并在为空时移除。'
        elif live_snap.wc_copied and live_snap.wc_item == 'normal':
            manual_keep.append(RollbackPreviewItem(
                relative_path=rel_p,
                category='manual_keep',
                reason='该路径属于 SVN 带历史复制引入目录的子节点，无法脱离父目录单独非递归还原，已保留现场交人工处理。',
                action_plan='keep_for_manual',
                node_kind=live_snap.node_kind,
                wc_item=live_snap.wc_item,
                wc_props=live_snap.wc_props,
                live_wc_revision=live_snap.wc_revision,
                live_wc_copied=True,
                live_content_sha256=live_snap.content_sha256,
                live_props_sha256=live_snap.props_sha256,
                recorded_batch_id=batch_rec.batch_id,
                recorded_revisions=batch_rec.source_revisions,
                manual_guidance='请随所属复制目录一起在 IDEA / TortoiseSVN 中核实后手工处理。',
            ))
            continue
        elif live_snap.node_kind == 'dir':
            action_plan = 'svn_revert_empty'
            reason = f'归属批次 {batch_rec.batch_id} 的目录属性变更（含 svn:mergeinfo），将以 `--depth empty` 仅还原目录自身属性，不影响子文件。'
        else:
            action_plan = 'svn_revert_empty'
            reason = f'归属批次 {batch_rec.batch_id}（r{",".join(str(r) for r in batch_rec.source_revisions)}），内容与属性指纹完全吻合且未提交，可单路径精准还原。'

        revertible.append(RollbackPreviewItem(
            relative_path=rel_p,
            category='revertible',
            reason=reason,
            action_plan=action_plan,
            node_kind=live_snap.node_kind,
            wc_item=live_snap.wc_item,
            wc_props=live_snap.wc_props,
            live_wc_revision=live_snap.wc_revision,
            live_wc_copied=live_snap.wc_copied,
            live_content_sha256=live_snap.content_sha256,
            live_props_sha256=live_snap.props_sha256,
            recorded_batch_id=batch_rec.batch_id,
            recorded_revisions=batch_rec.source_revisions,
        ))

    # P0-02 二次保护：原子冲突组保护！若主文件关联的任何冲突辅助文件或 .prej 属性冲突材料被保留人工/禁止撤销，
    # 则主文件本身及其所有辅助材料必须整体降级为 manual_keep（防止 `svn revert <main_file>` 间接删除受保护冲突材料！）
    non_rev_paths = {it.relative_path for it in (*manual_keep, *forbidden)}
    blocked_conflict_members: set[str] = set()
    active_conflict_groups: dict[str, set[str]] = {}
    for main_p, aux_set in conflict_groups.items():
        group_members = {main_p} | aux_set
        if group_members.intersection(non_rev_paths):
            blocked_conflict_members.update(group_members)
        else:
            rev_path_set = {it.relative_path for it in revertible}
            if main_p not in rev_path_set or any(aux_p not in rev_path_set for aux_p in aux_set):
                blocked_conflict_members.update(group_members)
            else:
                active_conflict_groups[main_p] = set(aux_set)

    if blocked_conflict_members:
        kept_rev: list[RollbackPreviewItem] = []
        for it in revertible:
            if it.relative_path in blocked_conflict_members:
                manual_keep.append(replace(
                    it,
                    category='manual_keep',
                    action_plan='keep_for_manual',
                    reason='该冲突组内存在被人工修改或归属不明的冲突辅助/属性冲突材料；执行主文件 `svn revert` 会间接删除受保护材料，已将整个冲突组保留现场交人工处理。',
                    manual_guidance='请在 IDEA / TortoiseSVN 中核实并备份冲突材料后再手工处理。',
                ))
            else:
                kept_rev.append(it)
        revertible = kept_rev

    # 为保留在 revertible 中的冲突组标注原子执行归属（主文件 -> 关联辅助文件；辅助文件 -> 所属主文件，使用 None 区分无父级与根目录 `""`！）
    # P0-A 强不变式：任何 `unlink_created_aux` 若未关联到可撤销父节点，一律降级为 `manual_keep`（绝不允许冲突辅助文件脱离主节点单独删除！）
    aux_to_main: dict[str, str] = {}
    for main_p, aux_set in active_conflict_groups.items():
        for aux_p in aux_set:
            aux_to_main[aux_p] = main_p

    annotated_rev: list[RollbackPreviewItem] = []
    for it in revertible:
        if it.action_plan == 'unlink_created_aux' and it.relative_path not in aux_to_main:
            manual_keep.append(replace(
                it,
                category='manual_keep',
                action_plan='keep_for_manual',
                reason='冲突辅助材料缺少可核实且可同步撤销的所属主节点（或主节点元数据查询失败/已被人工保留），禁止单独删除辅助材料，已保留现场交人工处理。',
                manual_guidance='请先核实对应冲突主文件及冲突材料后再手工清理。',
            ))
            continue
        if it.relative_path in active_conflict_groups:
            annotated_rev.append(replace(
                it,
                conflict_aux_paths=tuple(sorted(active_conflict_groups[it.relative_path])),
            ))
        elif it.relative_path in aux_to_main:
            annotated_rev.append(replace(
                it,
                conflict_parent_path=aux_to_main[it.relative_path],
            ))
        else:
            annotated_rev.append(it)
    revertible = annotated_rev

    # 二次保护：若某个任务新增目录（added dir）下方存在任意保留现场/禁止撤销子项，或磁盘上存在未归属子项，则该目录降级为 manual_keep
    non_revertible_paths = {it.relative_path for it in (*manual_keep, *forbidden)}
    revertible_paths = {it.relative_path for it in revertible}
    final_revertible: list[RollbackPreviewItem] = []
    for it in revertible:
        if it.action_plan == 'svn_revert_and_rmdir_added_dir' and it.relative_path:
            prefix = f'{it.relative_path}/'
            has_protected_descendant = any(p.startswith(prefix) for p in non_revertible_paths)
            has_unlisted_child = False
            abs_dir = os.path.abspath(os.path.join(abs_wc, *it.relative_path.split('/')))
            if os.path.isdir(abs_dir):
                for child_name in os.listdir(abs_dir):
                    child_rel = f'{it.relative_path}/{child_name}'
                    if child_rel not in revertible_paths:
                        has_unlisted_child = True
                        break
            if has_protected_descendant or has_unlisted_child:
                manual_keep.append(replace(
                    it,
                    category='manual_keep',
                    action_plan='keep_for_manual',
                    reason='该新增目录内包含外部保存或不可自动撤销的子项，已保留目录现场交人工处理。',
                    manual_guidance='待目录内人工保留项处理完毕后再手工删除目录。',
                ))
                continue
        final_revertible.append(it)

    all_items = [*final_revertible, *manual_keep, *forbidden]
    fp = _compute_preview_fingerprint(
        journal, abs_wc, baseline.wc_revision, baseline.repo_uuid, baseline.target_url, all_items
    )
    can_exec = (not blocking) and bool(final_revertible)
    return RollbackPreview(
        task_id=journal.task_id,
        wc_path=abs_wc,
        baseline_wc_revision=baseline.wc_revision,
        preview_fingerprint=fp,
        generated_at=_utc_now_iso(),
        journal_revision=journal.journal_revision,
        revertible_items=tuple(final_revertible),
        manual_keep_items=tuple(sorted(manual_keep, key=lambda x: x.relative_path)),
        forbidden_items=tuple(sorted(forbidden, key=lambda x: x.relative_path)),
        blocking_reasons=tuple(blocking),
        can_execute=can_exec,
    )


def inspect_task_recovery(
    wc_path: str,
    *,
    task_id: str = '',
    tasks_dir: str | None = None,
    process_liveness_checker=None,
    cancel_token: SvnCancelToken | None = None,
) -> TaskRecoveryReport:
    """重启/进入页面时的 100% 只读恢复核查：严格校验锁三态、索引完整性、工作副本真实路径一致性与三类回滚预览。"""
    abs_wc = os.path.realpath(os.path.abspath(str(wc_path or '').strip()))
    diagnostics: list[str] = []

    lock_info, lock_corrupt = read_wc_lock(abs_wc, tasks_dir=tasks_dir)
    lock_owner_state = 'none'
    original_alive = False
    lock_msg = '当前无活动任务锁'
    if lock_corrupt:
        lock_owner_state = 'corrupted'
        lock_msg = lock_corrupt
        diagnostics.append(lock_corrupt)
    elif lock_info is not None:
        lock_owner_state, reason = inspect_lock_owner_state(lock_info, process_state_checker=process_liveness_checker)
        lock_msg = reason
        if lock_owner_state == 'alive':
            original_alive = True
            diagnostics.append(f'原任务进程仍在运行（task={lock_info.task_id}，{reason}），已禁止并行继续、回滚或接管。')
        elif lock_owner_state == 'unknown':
            diagnostics.append(f'无法确认原持锁进程状态（task={lock_info.task_id}，{reason}），已按安全原则保留锁并禁止并发写入。')
        else:
            diagnostics.append(f'检测到异常退出残留任务锁（task={lock_info.task_id}，{reason}），已进入只读恢复核查模式。')

    lock_blocks_ops = lock_owner_state in ('alive', 'unknown', 'corrupted')

    resolved_task_id = str(task_id or '').strip()
    if not resolved_task_id and lock_info is not None and lock_info.task_id:
        resolved_task_id = lock_info.task_id

    index_corrupted = False
    if not resolved_task_id:
        idx_tid, idx_err = find_latest_task_id_for_wc(abs_wc, tasks_dir=tasks_dir)
        if idx_err:
            index_corrupted = True
            diagnostics.append(idx_err)
            return TaskRecoveryReport(
                wc_path=abs_wc,
                has_task=True,
                index_corrupted=True,
                original_process_alive=original_alive,
                lock_owner_state=lock_owner_state,
                lock_info=lock_info,
                lock_status_message=lock_msg,
                can_resume=False,
                resume_disabled_reason='活动任务索引损坏无法定位历史任务，禁止继续合并。',
                can_rollback=False,
                rollback_disabled_reason='活动任务索引损坏无法核实归属，禁止自动回滚。',
                can_manual_takeover=not lock_blocks_ops,
                manual_takeover_disabled_reason='原持锁进程存活或状态未知，禁止接管。' if lock_blocks_ops else '',
                diagnostics=tuple(diagnostics),
            )
        resolved_task_id = idx_tid

    if not resolved_task_id:
        return TaskRecoveryReport(
            wc_path=abs_wc,
            has_task=False,
            original_process_alive=original_alive,
            lock_owner_state=lock_owner_state,
            lock_info=lock_info,
            lock_status_message=lock_msg,
            diagnostics=tuple(diagnostics),
        )

    try:
        journal = load_task_journal(resolved_task_id, tasks_dir=tasks_dir)
    except JournalIntegrityError as exc:
        diagnostics.append(str(exc))
        return TaskRecoveryReport(
            wc_path=abs_wc,
            has_task=True,
            task_id=resolved_task_id,
            journal_corrupted=True,
            original_process_alive=original_alive,
            lock_owner_state=lock_owner_state,
            lock_info=lock_info,
            lock_status_message=lock_msg,
            can_resume=False,
            resume_disabled_reason='预写日志损坏无法解析，禁止继续合并。',
            can_rollback=False,
            rollback_disabled_reason='预写日志损坏无法核实归属，禁止自动回滚。',
            can_manual_takeover=not lock_blocks_ops,
            manual_takeover_disabled_reason='原操作仍在运行或状态未知，请待确认停止后再接管。' if lock_blocks_ops else '',
            diagnostics=tuple(diagnostics),
        )

    # P0-03：严格核验请求目录与预写日志/基线真实目录一致，防止同 URL 双检出索引串台
    wc_path_mismatch = normalize_wc_key(journal.target_wc_path) != normalize_wc_key(abs_wc)
    if wc_path_mismatch:
        diagnostics.append(
            f'目标工作副本目录不匹配：请求目录 `{abs_wc}` 与任务 `{journal.task_id}` 记录目录 `{journal.target_wc_path}` 不一致，已禁止继续合并与自动回滚。'
        )

    # P1-A2：判定已完成批次前先读取实时工作副本状态，并将涉及实时未解决冲突的批次移出当前已完成清单（历史记录保持不变）
    live_wc_snap: SvnWorkingCopySnapshot | None = None
    live_wc_error = ''
    live_conflict_paths: set[str] = set()
    if not wc_path_mismatch:
        try:
            live_wc_snap = get_working_copy_snapshot(abs_wc, check_remote=False, cancel_token=cancel_token)
            live_conflict_paths = {
                _normalize_rel_path(e.path) for e in live_wc_snap.entries if e.has_conflict
            }
        except CodeMergeSvnError as exc:
            live_wc_error = f'核查工作副本状态失败：{exc}'
            diagnostics.append(live_wc_error)

    completed_revs: list[int] = []
    in_flight_revs: list[int] = []
    has_unrecorded_batch = False
    has_failed_or_conflict = False
    for b in journal.batches:
        if is_batch_verified_completed(b):
            if not wc_path_mismatch and live_wc_snap is None:
                has_failed_or_conflict = True
                in_flight_revs.extend(b.source_revisions)
                diagnostics.append(
                    f'批次 {b.batch_id} 因实时工作副本状态读取失败暂无法确认是否仍无冲突，未计入当前已完成修订。'
                )
            elif live_wc_snap is not None:
                hit_conflicts = batch_affected_by_live_conflicts(b, live_conflict_paths)
                if hit_conflicts or (live_wc_snap.has_conflicts and not live_conflict_paths):
                    has_failed_or_conflict = True
                    in_flight_revs.extend(b.source_revisions)
                    conflict_desc = '、'.join(
                        p or '<工作副本根目录>' for p in sorted(hit_conflicts)[:5]
                    ) or '工作副本存在冲突标记'
                    diagnostics.append(
                        f'批次 {b.batch_id} 涉及路径当前存在未解决的 SVN 冲突（{conflict_desc}），'
                        '已从当前已完成修订中移出（历史落账快照保留），须先处理冲突或核实。'
                    )
                else:
                    completed_revs.extend(b.source_revisions)
            else:
                completed_revs.extend(b.source_revisions)
        elif b.status == 'completed':
            has_failed_or_conflict = True
            in_flight_revs.extend(b.source_revisions)
            if batch_has_unresolved_conflict(b):
                diagnostics.append(
                    f'批次 {b.batch_id} 快照存在未解决的 SVN 冲突，未计入已完成修订，须先处理冲突或回滚。'
                )
            else:
                diagnostics.append(
                    f'批次 {b.batch_id} 存在外部污染、未归属修改或缺少独立写后证据的路径，未计入已完成修订，须先核实或回滚。'
                )
        elif b.status in ('intent_logged', 'executing', 'interrupted_unknown'):
            has_unrecorded_batch = True
            in_flight_revs.extend(b.source_revisions)
            diagnostics.append(
                f'批次 {b.batch_id}（r{",".join(str(r) for r in b.source_revisions)}）在落账前中断（状态：{b.status}），'
                '禁止重放或跳过，须先核实现场。'
            )
        elif b.status in ('paused_conflict', 'failed'):
            has_failed_or_conflict = True
            in_flight_revs.extend(b.source_revisions)
            diagnostics.append(f'批次 {b.batch_id} 处于暂停/失败状态（{b.status}），须先解决冲突或核实后再推进。')

    done_or_inflight = set(completed_revs) | set(in_flight_revs)
    skipped_rev_set = {int(r) for r, _reason in journal.skipped_revisions}
    planned_rev_seq = [r for b in journal.planned_batches for r in b] if journal.planned_batches else [
        r for r in journal.selected_revisions if r not in skipped_rev_set
    ]
    remaining_revs = tuple(r for r in planned_rev_seq if r not in done_or_inflight)

    has_interrupted_rollback = False
    has_partial_rollback_mutation = False
    for rb in journal.rollback_records:
        if rb.status in ('intent_logged', 'executing', 'interrupted'):
            has_interrupted_rollback = True
            if rb.in_flight_paths:
                diagnostics.append(
                    f'上次精准回滚 {rb.rollback_id} 在执行路径 {list(rb.in_flight_paths)} 时中断（结果尚未确认），'
                    '已保留该组交人工核实，绝不再自动撤销。'
                )
            elif not rb.in_flight_paths_tracked and rb.status in ('executing', 'interrupted'):
                diagnostics.append(
                    f'上次精准回滚 {rb.rollback_id} 为缺少逐项执行意图的旧中断记录（已还原 {len(rb.reverted_paths)}/{len(rb.planned_paths)} 项），'
                    '未确认剩余项已按保守原则保留人工核实。'
                )
            else:
                diagnostics.append(
                    f'上次精准回滚 {rb.rollback_id} 在途中中断（已还原 {len(rb.reverted_paths)}/{len(rb.planned_paths)} 项），'
                    '请核实当前现场后决定继续精准回滚或人工接管。'
                )
        elif rb.status in ('partial_completed', 'failed') or rb.reverted_paths or rb.in_flight_paths:
            has_partial_rollback_mutation = True
            if rb.in_flight_paths:
                diagnostics.append(
                    f'上次精准回滚 {rb.rollback_id} 存在执行结果未确认路径 {list(rb.in_flight_paths)}（状态：{rb.status}），'
                    '已保留该组交人工核实，原有合并计划已失效。'
                )
            else:
                diagnostics.append(
                    f'上次精准回滚 {rb.rollback_id} 已撤销 {len(rb.reverted_paths)} 项前置变更（状态：{rb.status}），'
                    '原有合并计划已失效，禁止直接继续执行后续批次。'
                )

    preview: RollbackPreview | None = None
    if not wc_path_mismatch and live_wc_snap is not None:
        try:
            preview = build_rollback_preview(
                journal,
                expected_wc_path=abs_wc,
                tasks_dir=tasks_dir,
                wc_snapshot=live_wc_snap,
                process_liveness_checker=process_liveness_checker,
                cancel_token=cancel_token,
            )
        except CodeMergeSvnError as exc:
            diagnostics.append(f'核查工作副本状态失败：{exc}')

    # 计算三项恢复操作可用性（严格遵循设计定稿第 7 节与 Stage 3B S3B-2 受控冲突恢复契约）
    from tools.code_merge.svn_write_guard import is_stage3b_execution_enabled as _is_s3b_enabled
    s3b_enabled = _is_s3b_enabled()
    paused_conflict_batches = [
        b for b in journal.batches
        if (
            b.status == 'paused_conflict'
            and not b.contaminated_paths
            and not b.unverified_paths
            and not b.unverified_unversioned_paths
            and not b.external_unattributed_paths
        )
    ]
    has_non_recoverable_issue = any(
        b.status == 'failed'
        or (b.status == 'completed' and not is_batch_verified_completed(b))
        or (
            b.status == 'paused_conflict'
            and (
                b.contaminated_paths
                or b.unverified_paths
                or b.unverified_unversioned_paths
                or b.external_unattributed_paths
            )
        )
        for b in journal.batches
    )
    can_resume = False
    resume_reason = ''
    if lock_owner_state == 'alive':
        resume_reason = '原合并操作仍在运行，禁止并行继续合并。'
    elif lock_owner_state == 'unknown':
        resume_reason = '无法确认原持锁进程状态，按安全原则禁止继续合并。'
    elif lock_corrupt:
        resume_reason = '任务锁文件损坏，禁止继续合并。'
    elif wc_path_mismatch:
        resume_reason = '工作副本目录与任务日志不一致，禁止继续合并。'
    elif journal.task_state in ('manual_takeover', 'rolled_back', 'aborted'):
        resume_reason = f'任务当前状态为 `{journal.task_state}`，禁止继续自动调度合并。'
    elif not journal.approval_bound:
        resume_reason = '任务尚未绑定当前基线下的 Stage 2 审批计划（或更新后尚未重新预检），禁止继续合并。'
    elif has_unrecorded_batch:
        resume_reason = '存在未落账中断批次，禁止盲目重放或跳过，请先精准回滚或人工接管。'
    elif has_non_recoverable_issue:
        resume_reason = '存在失败、污染或未核实批次，禁止自动继续合并，请核实回滚或人工接管。'
    elif has_interrupted_rollback:
        resume_reason = '上次精准回滚尚未完成，禁止继续合并。'
    elif has_partial_rollback_mutation:
        resume_reason = '上次部分精准回滚已改变工作副本现场，原有前置合并结果已失效，禁止直接继续合并。'
    elif not s3b_enabled:
        resume_reason = 'Stage 3B 实际合并写入门禁当前处于关闭状态（STAGE3B_EXECUTION_ENABLED = False）。'
    elif paused_conflict_batches:
        can_resume = True
    elif not remaining_revs:
        resume_reason = '已无剩余待执行修订号（已锁定原选版范围，不会从新日志扩充）。'
    else:
        can_resume = True

    can_rollback = False
    rollback_reason = ''
    if lock_owner_state == 'alive':
        rollback_reason = '原操作仍在运行，禁止并行回滚。'
    elif lock_owner_state == 'unknown':
        rollback_reason = '无法确认原持锁进程状态，禁止自动回滚。'
    elif lock_corrupt:
        rollback_reason = '任务锁文件损坏，禁止自动回滚。'
    elif wc_path_mismatch:
        rollback_reason = '工作副本目录与任务日志不一致，禁止自动回滚。'
    elif journal.task_state in ('manual_takeover', 'rolled_back', 'aborted'):
        rollback_reason = f'任务已处于 `{journal.task_state}` 状态，禁止再执行自动回滚。'
    elif preview is None:
        rollback_reason = '无法生成回滚预览（工作副本核查失败）。'
    elif preview.blocking_reasons:
        rollback_reason = '；'.join(preview.blocking_reasons)
    elif not preview.revertible_items:
        if preview.manual_keep_items or preview.forbidden_items:
            rollback_reason = (
                f'无可安全自动撤销项（保留现场交人工 {len(preview.manual_keep_items)} 项，'
                f'禁止自动撤销 {len(preview.forbidden_items)} 项）。'
            )
        else:
            rollback_reason = '工作副本与合并基准一致，无需回滚。'
    else:
        can_rollback = True

    can_takeover = (not lock_blocks_ops) and (not wc_path_mismatch) and (journal.task_state != 'manual_takeover')
    if lock_blocks_ops:
        takeover_reason = '原操作仍在运行或进程状态未知，请确认停止后再执行人工接管。'
    elif wc_path_mismatch:
        takeover_reason = '工作副本目录与任务日志不一致，禁止跨工作副本接管其他任务。'
    elif journal.task_state == 'manual_takeover':
        takeover_reason = '当前任务已完成人工接管。'
    else:
        takeover_reason = ''

    return TaskRecoveryReport(
        wc_path=abs_wc,
        has_task=True,
        task_id=journal.task_id,
        task_state=journal.task_state,
        journal_corrupted=False,
        index_corrupted=index_corrupted,
        original_process_alive=original_alive,
        lock_owner_state=lock_owner_state,
        lock_info=lock_info,
        lock_status_message=lock_msg,
        completed_revisions=tuple(sorted(set(completed_revs))),
        in_flight_revisions=tuple(sorted(set(in_flight_revs))),
        remaining_revisions=remaining_revs,
        has_unrecorded_batch=has_unrecorded_batch,
        has_failed_or_conflict_batch=has_failed_or_conflict,
        has_interrupted_rollback=has_interrupted_rollback,
        can_resume=can_resume,
        resume_disabled_reason=resume_reason,
        can_rollback=can_rollback,
        rollback_disabled_reason=rollback_reason,
        can_manual_takeover=can_takeover,
        manual_takeover_disabled_reason=takeover_reason,
        rollback_preview=preview,
        diagnostics=tuple(diagnostics),
        journal=journal,
    )


def _rollback_sort_key(item: RollbackPreviewItem) -> tuple[int, int, str]:
    """安全还原顺序：先清理未跟踪辅助文件与深层普通文件，最后处理浅层目录与工作副本根目录。"""
    depth = 0 if not item.relative_path else item.relative_path.count('/') + 1
    is_dir_rank = 1 if item.node_kind == 'dir' else 0
    return (is_dir_rank, -depth, item.relative_path)


def _verify_single_path_matches_preview(
    abs_wc: str,
    item: RollbackPreviewItem,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[bool, str]:
    """O(1) 单路径回滚前二次校验（完整核对存在性、节点、内容、属性、版本、复制/切换/树冲突/移动状态）。"""
    try:
        live = capture_single_path_snapshot(abs_wc, item.relative_path, cancel_token=cancel_token)
    except CodeMergeSvnError as exc:
        return False, f'回滚前实时核查失败（{sanitize_journal_summary(str(exc))}），已立即停止以保护现场'
    if live.wc_item != item.wc_item or live.wc_props != item.wc_props:
        return False, f'回滚执行期间状态发生变化（{item.wc_item}/{item.wc_props} -> {live.wc_item}/{live.wc_props}）'
    if live.wc_revision != item.live_wc_revision:
        return False, f'回滚执行期间路径基线版本发生变化（r{item.live_wc_revision} -> r{live.wc_revision}）'
    if live.wc_copied != item.live_wc_copied or live.wc_switched != item.live_wc_switched or live.wc_tree_conflicted != item.live_wc_tree_conflicted:
        return False, '回滚执行期间路径复制/切换/树冲突状态发生变化，已立即停止后续回滚'
    if live.moved_from != item.live_moved_from or live.moved_to != item.live_moved_to:
        return False, '回滚执行期间路径移动配对状态发生变化，已立即停止后续回滚'
    if live.node_kind != item.node_kind or live.content_sha256 != item.live_content_sha256:
        return False, '回滚执行期间文件内容发生变化（疑似外部并发保存），已立即停止以保护最新内容'
    if live.props_sha256 != item.live_props_sha256:
        return False, '回滚执行期间 SVN 属性发生变化，已立即停止后续回滚'
    return True, ''


def execute_precise_rollback(
    *,
    task_id: str,
    expected_preview_fingerprint: str,
    user_confirmed: bool,
    expected_wc_path: str = '',
    tasks_dir: str | None = None,
    process_liveness_checker=None,
    cancel_token: SvnCancelToken | None = None,
    _per_path_hook=None,
) -> RollbackExecutionResult:
    """执行经用户确认且绑定预览指纹的三类精准回滚（锁内重读日志、首写前漂移零写入、中途漂移立即停机）。"""
    if not user_confirmed:
        return RollbackExecutionResult(
            task_id=task_id,
            rollback_id='',
            status='blocked',
            summary='未收到用户明确确认，禁止执行精准回滚。',
        )
    if not str(expected_preview_fingerprint or '').strip():
        return RollbackExecutionResult(
            task_id=task_id,
            rollback_id='',
            status='blocked',
            summary='缺少回滚预览指纹绑定，请先生成并审阅回滚预览。',
        )

    # 先读取目标目录用于定位独占锁；持锁后必须重新从磁盘加载最新日志以防接管竞态（P1-04）
    try:
        initial_journal = load_task_journal(task_id, tasks_dir=tasks_dir)
    except JournalIntegrityError as exc:
        return RollbackExecutionResult(
            task_id=task_id,
            rollback_id='',
            status='blocked',
            summary=str(exc),
        )

    abs_wc = os.path.realpath(os.path.abspath(initial_journal.target_wc_path))
    if expected_wc_path and normalize_wc_key(expected_wc_path) != normalize_wc_key(abs_wc):
        return RollbackExecutionResult(
            task_id=task_id,
            rollback_id='',
            status='blocked',
            summary=f'请求工作副本目录（{expected_wc_path}）与任务日志目录（{initial_journal.target_wc_path}）不一致，已阻止回滚。',
            journal=initial_journal,
        )

    rollback_id = f'rb-{uuid.uuid4().hex[:10]}'
    lock = WorkingCopyTaskLock(
        abs_wc,
        task_id=initial_journal.task_id,
        active_operation='rolling_back',
        active_batch_id=rollback_id,
        tasks_dir=tasks_dir,
        process_liveness_checker=process_liveness_checker,
    )
    try:
        my_lock_info = lock.acquire(allow_reclaim_stale=True)
    except WorkingCopyLockError as exc:
        return RollbackExecutionResult(
            task_id=initial_journal.task_id,
            rollback_id=rollback_id,
            status='blocked',
            summary=str(exc),
            journal=initial_journal,
        )

    try:
        # P1-04：持锁后立即重读磁盘最新日志！若另一窗口刚刚执行了人工接管或已回滚，立刻阻断！
        try:
            journal = load_task_journal(task_id, tasks_dir=tasks_dir)
        except JournalIntegrityError as exc:
            return RollbackExecutionResult(
                task_id=task_id,
                rollback_id=rollback_id,
                status='blocked',
                summary=str(exc),
            )

        if journal.task_state in ('manual_takeover', 'rolled_back', 'aborted'):
            return RollbackExecutionResult(
                task_id=journal.task_id,
                rollback_id=rollback_id,
                status='blocked',
                summary=f'任务已变更为 `{journal.task_state}`，原有回滚预览与确认已作废（0 项还原）。',
                journal=journal,
            )
        if journal.baseline is None:
            return RollbackExecutionResult(
                task_id=journal.task_id,
                rollback_id=rollback_id,
                status='blocked',
                summary='任务缺少干净恢复基准，禁止自动回滚。',
                journal=journal,
            )

        # 持锁后再次只读生成实时预览并严格比对预览指纹（忽略本次执行自己持有的 lock_nonce）
        live_preview = build_rollback_preview(
            journal,
            expected_wc_path=expected_wc_path or abs_wc,
            tasks_dir=tasks_dir,
            process_liveness_checker=process_liveness_checker,
            ignore_lock_nonce=my_lock_info.lock_nonce,
            cancel_token=cancel_token,
        )
        if live_preview.blocking_reasons:
            return RollbackExecutionResult(
                task_id=journal.task_id,
                rollback_id=rollback_id,
                status='blocked',
                summary='；'.join(live_preview.blocking_reasons),
                journal=journal,
            )
        if live_preview.preview_fingerprint != expected_preview_fingerprint:
            aborted_rec = RollbackJournalRecord(
                rollback_id=rollback_id,
                preview_fingerprint=expected_preview_fingerprint,
                status='aborted_drift',
                started_at=_utc_now_iso(),
                finished_at=_utc_now_iso(),
                summary='回滚预览后工作副本内容、状态、属性或任务状态已发生变化，已立即中止回滚（0 项还原），请重新核实预览。',
            )
            journal = save_task_journal(
                replace(journal, rollback_records=(*journal.rollback_records, aborted_rec)),
                tasks_dir=tasks_dir,
            )
            return RollbackExecutionResult(
                task_id=journal.task_id,
                rollback_id=rollback_id,
                status='aborted_drift',
                preserved_manual_paths=tuple(it.relative_path for it in live_preview.manual_keep_items),
                preserved_forbidden_paths=tuple(it.relative_path for it in live_preview.forbidden_items),
                summary=aborted_rec.summary,
                journal=journal,
            )

        if not live_preview.revertible_items:
            return RollbackExecutionResult(
                task_id=journal.task_id,
                rollback_id=rollback_id,
                status='blocked',
                preserved_manual_paths=tuple(it.relative_path for it in live_preview.manual_keep_items),
                preserved_forbidden_paths=tuple(it.relative_path for it in live_preview.forbidden_items),
                summary='当前无可安全自动撤销项，已保留全部人工现场与禁止项。',
                journal=journal,
            )

        # P0-02 / P0-A：使用 `conflict_parent_path is not None` 区分无父级与根目录 `""`（确保根目录 `dir_conflicts.prej` 归属根目录原子执行单元！）
        aux_item_by_path = {it.relative_path: it for it in live_preview.revertible_items if it.conflict_parent_path is not None}
        standalone_items = sorted(
            (it for it in live_preview.revertible_items if it.conflict_parent_path is None),
            key=_rollback_sort_key,
        )
        execution_units: list[tuple[RollbackPreviewItem, tuple[RollbackPreviewItem, ...]]] = []
        for main_it in standalone_items:
            grouped_aux = tuple(
                aux_item_by_path[ap] for ap in main_it.conflict_aux_paths if ap in aux_item_by_path
            )
            execution_units.append((main_it, grouped_aux))

        planned_paths = tuple(
            p
            for main_it, aux_its in execution_units
            for p in (main_it.relative_path, *(a.relative_path for a in aux_its))
        )

        # 写前持久化回滚意图（日志不可持久化时抛出 JournalPersistenceError，0 文件改动！）
        rb_rec = RollbackJournalRecord(
            rollback_id=rollback_id,
            preview_fingerprint=expected_preview_fingerprint,
            status='intent_logged',
            planned_paths=planned_paths,
            started_at=_utc_now_iso(),
        )
        journal = save_task_journal(
            replace(
                journal,
                task_state='rollback_in_progress',
                rollback_records=(*journal.rollback_records, rb_rec),
            ),
            tasks_dir=tasks_dir,
        )

        rb_rec = replace(rb_rec, status='executing')
        journal = save_task_journal(
            replace(journal, rollback_records=(*journal.rollback_records[:-1], rb_rec)),
            tasks_dir=tasks_dir,
        )

        reverted: list[str] = []
        skipped: list[str] = []
        failed: dict[str, str] = {}
        aborted_mid_drift = False
        baseline_unv = set(journal.baseline.unversioned_paths_at_start)

        def _remaining_paths_after(unit_index: int) -> list[str]:
            out: list[str] = []
            for m_rem, a_rems in execution_units[unit_index + 1:]:
                out.append(m_rem.relative_path)
                out.extend(a.relative_path for a in a_rems)
            return out

        for unit_idx, (item, aux_items) in enumerate(execution_units):
            if _per_path_hook is not None:
                _per_path_hook(item.relative_path)

            unit_paths = (item.relative_path, *(a.relative_path for a in aux_items))

            def _record_unit_drift_abort(bad_path: str, bad_reason: str, *, clear_in_flight: bool) -> None:
                failed[bad_path] = bad_reason
                for u_p in unit_paths:
                    if u_p != bad_path:
                        skipped.append(u_p)
                skipped.extend(_remaining_paths_after(unit_idx))
                upd_kwargs = {
                    'reverted_paths': tuple(reverted),
                    'skipped_paths': tuple(skipped),
                    'failed_paths': dict(failed),
                }
                if clear_in_flight:
                    upd_kwargs['in_flight_paths'] = ()
                nonlocal rb_rec, journal
                rb_rec = replace(rb_rec, **upd_kwargs)
                journal = save_task_journal(
                    replace(journal, rollback_records=(*journal.rollback_records[:-1], rb_rec)),
                    tasks_dir=tasks_dir,
                )

            # 写意图前先做一次只读复查（避免明显漂移产生无谓在途意图）
            pre_bad = _recheck_execution_unit_before_mutate(
                abs_wc, item, aux_items, cancel_token=cancel_token
            )
            if pre_bad is not None:
                aborted_mid_drift = True
                _record_unit_drift_abort(pre_bad[0], pre_bad[1], clear_in_flight=False)
                break

            # P0-B：执行当前单元（主文件及其全部关联冲突辅助材料）的真实撤销/删除前，先持久化执行意图 `in_flight_paths`；
            # 若此步落盘失败将直接抛出 JournalPersistenceError（本单元 0 改动）；
            # 若命令已执行但成功记录落盘前断电/崩溃，重启后整组保留人工核实，绝不再自动撤销！
            rb_rec = replace(
                rb_rec,
                reverted_paths=tuple(reverted),
                skipped_paths=tuple(skipped),
                failed_paths=dict(failed),
                in_flight_paths=unit_paths,
            )
            journal = save_task_journal(
                replace(journal, rollback_records=(*journal.rollback_records[:-1], rb_rec)),
                tasks_dir=tasks_dir,
            )

            # P0-B 阻断反例 1：持久化 `in_flight_paths` 与等待共享索引锁期间用户仍可能保存新正文或修改冲突材料，
            # 因此紧邻真实 `svn revert` / 删除前必须再次复查主文件、冲突元数据与全部关联材料！
            post_intent_bad = _recheck_execution_unit_before_mutate(
                abs_wc, item, aux_items, cancel_token=cancel_token
            )
            if post_intent_bad is not None:
                aborted_mid_drift = True
                _record_unit_drift_abort(post_intent_bad[0], post_intent_bad[1], clear_in_flight=True)
                break

            _, abs_target = resolve_safe_wc_path(abs_wc, item.relative_path)

            try:
                if item.action_plan == 'unlink_created_aux':
                    if item.relative_path in baseline_unv:
                        raise CodeMergeSvnError('拒绝删除任务开始前原有的未跟踪文件。')
                    if os.path.isfile(abs_target):
                        live_sha, _ = compute_file_sha256_full(abs_target)
                        if live_sha != item.live_content_sha256:
                            raise CodeMergeSvnError('辅助文件删除前指纹漂移，已中止以保护最新内容。')
                        os.unlink(abs_target)
                elif item.action_plan == 'svn_revert_and_unlink_added_file':
                    run_guarded_nonrecursive_revert(
                        abs_wc, item.relative_path, cancel_token=cancel_token, task_lock=lock
                    )
                    _, abs_check = resolve_safe_wc_path(abs_wc, item.relative_path)
                    if item.relative_path not in baseline_unv and os.path.isfile(abs_check):
                        leftover_sha, _ = compute_file_sha256_full(abs_check)
                        if leftover_sha != item.live_content_sha256:
                            raise CodeMergeSvnError('取消新增调度后残留文件指纹变化，已保留文件供人工核实。')
                        os.unlink(abs_check)
                elif item.action_plan == 'svn_revert_and_rmdir_added_dir':
                    run_guarded_nonrecursive_revert(
                        abs_wc, item.relative_path, cancel_token=cancel_token, task_lock=lock
                    )
                    _, abs_dir_check = resolve_safe_wc_path(abs_wc, item.relative_path)
                    if os.path.isdir(abs_dir_check):
                        if os.listdir(abs_dir_check):
                            raise CodeMergeSvnError('取消目录新增调度后目录非空，已保留目录现场交人工处理。')
                        os.rmdir(abs_dir_check)
                else:
                    run_guarded_nonrecursive_revert(
                        abs_wc, item.relative_path, cancel_token=cancel_token, task_lock=lock
                    )

                reverted.append(item.relative_path)

                # P0-02：主文件 `svn revert` 完成后，按 SVN 实际清理结果逐项验收关联冲突材料（不重复清理、不误报漂移！）
                for aux_idx, aux_it in enumerate(aux_items):
                    _, abs_aux = resolve_safe_wc_path(abs_wc, aux_it.relative_path)
                    if not os.path.exists(abs_aux):
                        reverted.append(aux_it.relative_path)
                        continue
                    if aux_it.relative_path in baseline_unv:
                        raise CodeMergeSvnError(f'拒绝删除任务开始前原有的未跟踪文件：{aux_it.relative_path}')
                    if os.path.isfile(abs_aux):
                        cur_aux_sha, _ = compute_file_sha256_full(abs_aux)
                        if cur_aux_sha != aux_it.live_content_sha256:
                            aborted_mid_drift = True
                            failed[aux_it.relative_path] = '残留冲突辅助文件在清理前指纹发生变化，已保留并立即停机'
                            skipped.extend(a.relative_path for a in aux_items[aux_idx + 1:])
                            skipped.extend(_remaining_paths_after(unit_idx))
                            break
                        os.unlink(abs_aux)
                        reverted.append(aux_it.relative_path)
                if aborted_mid_drift:
                    rb_rec = replace(
                        rb_rec,
                        reverted_paths=tuple(reverted),
                        skipped_paths=tuple(skipped),
                        failed_paths=dict(failed),
                        in_flight_paths=(),
                    )
                    journal = save_task_journal(
                        replace(journal, rollback_records=(*journal.rollback_records[:-1], rb_rec)),
                        tasks_dir=tasks_dir,
                    )
                    break
            except (CodeMergeSvnError, OSError) as exc:
                # 任一步执行失败或结果不明 -> 立即停机，保留未确认成员在 `in_flight_paths` 中防止重启二次撤销！
                aborted_mid_drift = True
                failed[item.relative_path] = sanitize_journal_summary(str(exc))
                for aux_it in aux_items:
                    if aux_it.relative_path not in reverted:
                        skipped.append(aux_it.relative_path)
                skipped.extend(_remaining_paths_after(unit_idx))
                unconfirmed_unit = tuple(p for p in unit_paths if p not in reverted)
                rb_rec = replace(
                    rb_rec,
                    reverted_paths=tuple(reverted),
                    skipped_paths=tuple(skipped),
                    failed_paths=dict(failed),
                    in_flight_paths=unconfirmed_unit,
                )
                journal = save_task_journal(
                    replace(journal, rollback_records=(*journal.rollback_records[:-1], rb_rec)),
                    tasks_dir=tasks_dir,
                )
                break

            # P0-B：本单元全部完成 -> 将 `reverted_paths` 更新与清除 `in_flight_paths` 在同一次原子落盘中提交！
            rb_rec = replace(
                rb_rec,
                reverted_paths=tuple(reverted),
                skipped_paths=tuple(skipped),
                failed_paths=dict(failed),
                in_flight_paths=(),
            )
            journal = save_task_journal(
                replace(journal, rollback_records=(*journal.rollback_records[:-1], rb_rec)),
                tasks_dir=tasks_dir,
            )

        # P1-02：回滚后逐项严格核验恢复状态（对照首次写前快照验证存在性、节点类型、内容指纹、修订号与属性指纹）
        unrestored: list[str] = []
        _, earliest_pre_map, _, _, _, _, _, _ = _collect_recorded_path_attribution(journal)
        plan_by_path = {it.relative_path: it for it in live_preview.revertible_items}
        for rel_p in reverted:
            plan_item = plan_by_path[rel_p]
            post_snap = capture_single_path_snapshot(abs_wc, rel_p, cancel_token=cancel_token)
            if plan_item.action_plan in ('unlink_created_aux', 'svn_revert_and_unlink_added_file', 'svn_revert_and_rmdir_added_dir'):
                if post_snap.exists or post_snap.wc_item != 'none':
                    unrestored.append(f'{rel_p}：预期已清理，当前仍存在（状态 {post_snap.wc_item}）')
            else:
                expected_props = journal.baseline.tracked_props_sha256.get(rel_p, {})
                pre_snap = earliest_pre_map.get(rel_p)
                if (
                    post_snap.wc_item != 'normal'
                    or post_snap.wc_props not in ('none', 'normal')
                    or post_snap.wc_tree_conflicted
                    or post_snap.wc_copied
                    or post_snap.props_sha256 != expected_props
                ):
                    unrestored.append(
                        f'{rel_p or "<工作副本根目录>"}：还原后状态或属性未与基线完全一致（状态 {post_snap.wc_item}/{post_snap.wc_props}）'
                    )
                elif pre_snap is not None and pre_snap.exists:
                    if (
                        not post_snap.exists
                        or post_snap.node_kind != pre_snap.node_kind
                        or (pre_snap.node_kind == 'file' and pre_snap.content_sha256 and post_snap.content_sha256 != pre_snap.content_sha256)
                        or (pre_snap.wc_revision is not None and post_snap.wc_revision != pre_snap.wc_revision)
                    ):
                        unrestored.append(
                            f'{rel_p or "<工作副本根目录>"}：还原后内容指纹或基线版本与写前快照不一致'
                        )

        manual_paths = tuple(it.relative_path for it in live_preview.manual_keep_items)
        forbidden_paths = tuple(it.relative_path for it in live_preview.forbidden_items)

        if aborted_mid_drift and not reverted:
            final_rb_status = 'aborted_drift'
            next_task_state = 'paused'
        elif failed or unrestored or skipped:
            final_rb_status = 'partial_completed' if reverted else 'failed'
            next_task_state = 'paused'
        elif manual_paths or forbidden_paths:
            final_rb_status = 'partial_completed'
            next_task_state = 'paused'
        else:
            final_rb_status = 'completed'
            next_task_state = 'rolled_back'

        summary_parts = [f'已精准还原 {len(reverted)}/{len(planned_paths)} 项']
        if skipped:
            summary_parts.append(f'中途漂移/异常已停机保留剩余 {len(skipped)} 项')
        if manual_paths:
            summary_parts.append(f'保留人工现场 {len(manual_paths)} 项')
        if forbidden_paths:
            summary_parts.append(f'禁止自动撤销 {len(forbidden_paths)} 项')
        if failed:
            summary_parts.append(f'异常/漂移项 {len(failed)} 项')
        if unrestored:
            summary_parts.append(f'后验未完全恢复 {len(unrestored)} 项')
        summary = '；'.join(summary_parts) + '。'

        rb_rec = replace(
            rb_rec,
            status=final_rb_status,
            reverted_paths=tuple(reverted),
            skipped_paths=tuple(skipped),
            failed_paths=dict(failed),
            finished_at=_utc_now_iso(),
            summary=summary,
        )
        journal = save_task_journal(
            replace(
                journal,
                task_state=next_task_state,
                rollback_records=(*journal.rollback_records[:-1], rb_rec),
            ),
            tasks_dir=tasks_dir,
        )
        return RollbackExecutionResult(
            task_id=journal.task_id,
            rollback_id=rollback_id,
            status=final_rb_status,
            reverted_paths=tuple(reverted),
            skipped_paths=tuple(skipped),
            preserved_manual_paths=manual_paths,
            preserved_forbidden_paths=forbidden_paths,
            failed_paths=dict(failed),
            unrestored_items=tuple(unrestored),
            summary=summary,
            journal=journal,
        )
    finally:
        lock.release()


def activate_manual_takeover(
    *,
    task_id: str,
    wc_path: str = '',
    reason: str = '用户选择人工接管现场',
    expected_journal_revision: int | None = None,
    tasks_dir: str | None = None,
    process_liveness_checker=None,
    cancel_token: SvnCancelToken | None = None,
) -> ManualTakeoverResult:
    """人工接管：严格核验工作副本真实目录、基线目录与日志版本 CAS，在对应工作副本独占锁内切换状态，支持损坏日志安全只读交接。"""
    journal_obj: MergeTaskJournal | None = None
    corrupted_err = ''
    clean_tid = str(task_id or '').strip()
    if clean_tid:
        try:
            journal_obj = load_task_journal(clean_tid, tasks_dir=tasks_dir)
        except JournalIntegrityError as exc:
            corrupted_err = str(exc)

    # P1-03：锁前先校验请求目录与日志/基线目录完全一致，严禁在目录 B 下接管属于目录 A 的任务！
    if journal_obj is not None:
        if wc_path and normalize_wc_key(wc_path) != normalize_wc_key(journal_obj.target_wc_path):
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                message=(
                    f'拒绝跨工作副本人工接管：请求目录 `{wc_path}` 与任务 `{journal_obj.task_id}` '
                    f'记录目录 `{journal_obj.target_wc_path}` 不一致。'
                ),
                journal=journal_obj,
            )
        if journal_obj.baseline is not None and normalize_wc_key(journal_obj.baseline.wc_path) != normalize_wc_key(journal_obj.target_wc_path):
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                message='任务日志目标目录与恢复基准目录不一致，拒绝人工接管。',
                journal=journal_obj,
            )

    target_wc = wc_path or (journal_obj.target_wc_path if journal_obj is not None else '')
    if not target_wc:
        return ManualTakeoverResult(
            task_id=clean_tid,
            succeeded=False,
            corrupted_journal=bool(corrupted_err),
            message=f'无法人工接管（缺少目标工作副本路径且日志读取失败）：{corrupted_err}',
        )

    abs_wc = os.path.realpath(os.path.abspath(target_wc))

    # 损坏日志交接时，也核对活动索引/锁中该工作副本关联的任务 ID（若可读且指向其他任务则禁止越权）
    if corrupted_err and clean_tid:
        idx_tid, idx_err = find_latest_task_id_for_wc(abs_wc, tasks_dir=tasks_dir)
        cur_lock, _ = read_wc_lock(abs_wc, tasks_dir=tasks_dir)
        lock_tid = cur_lock.task_id if cur_lock is not None else ''
        if not idx_err and idx_tid and idx_tid != clean_tid and lock_tid != clean_tid:
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                corrupted_journal=True,
                message=f'目标工作副本 `{abs_wc}` 当前关联任务为 `{idx_tid}`，与请求接管任务 `{clean_tid}` 不一致。',
            )

    lock = WorkingCopyTaskLock(
        abs_wc,
        task_id=clean_tid or 'manual-takeover',
        active_operation='manual_takeover',
        tasks_dir=tasks_dir,
        process_liveness_checker=process_liveness_checker,
    )
    try:
        lock.acquire(allow_reclaim_stale=True)
    except WorkingCopyLockError as exc:
        return ManualTakeoverResult(
            task_id=clean_tid,
            succeeded=False,
            corrupted_journal=bool(corrupted_err),
            message=f'无法人工接管：{exc}',
            journal=journal_obj,
        )

    try:
        # 持锁后再次读取当前现场与最新日志，确保与回滚执行严格互斥
        dirty_paths: list[str] = []
        conflict_paths: list[str] = []
        live_conflict_rel_paths: set[str] = set()
        live_wc_ok = False
        live_has_conflicts = False
        try:
            wc_snap = get_working_copy_snapshot(abs_wc, check_remote=False, cancel_token=cancel_token)
            live_wc_ok = True
            live_has_conflicts = bool(wc_snap.has_conflicts)
            for e in wc_snap.entries:
                rel_p = _normalize_rel_path(e.path)
                if _is_dirty_status_entry(e):
                    dirty_paths.append(rel_p or '<工作副本根目录>')
                if e.has_conflict:
                    conflict_paths.append(rel_p or '<工作副本根目录>')
                    live_conflict_rel_paths.add(rel_p)
        except CodeMergeSvnError:
            pass

        if corrupted_err or not clean_tid:
            # P1-04：损坏日志或损坏索引下提供安全只读交接（保留原损坏文件供排查，不崩溃、不覆盖、仅交付现场清单并释放旧死锁）
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=True,
                corrupted_journal=True,
                message=(
                    f'预写日志或活动索引损坏（{corrupted_err or "缺少有效任务 ID"}），已完成只读人工交接并清理已退出残留锁。'
                    '由于缺少可信日志证据，系统未执行任何还原，请直接在 IDEA 或 TortoiseSVN 中核对下列现场路径。'
                ),
                dirty_paths=tuple(sorted(set(dirty_paths))),
                conflict_paths=tuple(sorted(set(conflict_paths))),
                journal=None,
            )

        try:
            fresh_journal = load_task_journal(clean_tid, tasks_dir=tasks_dir)
        except JournalIntegrityError as exc:
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=True,
                corrupted_journal=True,
                message=f'持锁复读预写日志发现损坏（{exc}），已转为只读人工现场交接，未修改任何工作副本文件。',
                dirty_paths=tuple(sorted(set(dirty_paths))),
                conflict_paths=tuple(sorted(set(conflict_paths))),
                journal=None,
            )

        # P1-03：持锁后二次核对任务 ID、目标目录、基线目录、日志版本与终态约束
        if fresh_journal.task_id != clean_tid or normalize_wc_key(fresh_journal.target_wc_path) != normalize_wc_key(abs_wc):
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                message='持锁复核发现任务目录与当前锁定工作副本不一致，已拒绝人工接管。',
                journal=fresh_journal,
            )
        if fresh_journal.baseline is not None and normalize_wc_key(fresh_journal.baseline.wc_path) != normalize_wc_key(abs_wc):
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                message='持锁复核发现任务基线目录与当前锁定工作副本不一致，已拒绝人工接管。',
                journal=fresh_journal,
            )
        if expected_journal_revision is not None and fresh_journal.journal_revision != int(expected_journal_revision):
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                message=(
                    f'任务日志已更新至 v{fresh_journal.journal_revision}（状态 `{fresh_journal.task_state}`），'
                    f'请求基于旧版本 v{expected_journal_revision}，请刷新核查后再操作。'
                ),
                journal=fresh_journal,
            )
        if fresh_journal.task_state in ('manual_takeover', 'rolled_back', 'aborted'):
            return ManualTakeoverResult(
                task_id=clean_tid,
                succeeded=False,
                message=f'任务已处于终态 `{fresh_journal.task_state}`，禁止重复或覆盖接管状态。',
                journal=fresh_journal,
            )

        # P1-A2：交叉核对实时未解决 SVN 冲突与已完成批次涉及路径，受影响批次不列入当前已完成修订（历史快照不变）
        completed_revs_set: set[int] = set()
        conflict_downgraded_batches: list[str] = []
        for b in fresh_journal.batches:
            if not is_batch_verified_completed(b):
                continue
            if not live_wc_ok:
                conflict_downgraded_batches.append(b.batch_id)
                continue
            hit_conflicts = batch_affected_by_live_conflicts(b, live_conflict_rel_paths)
            if hit_conflicts or (live_has_conflicts and not live_conflict_rel_paths):
                conflict_downgraded_batches.append(b.batch_id)
                continue
            completed_revs_set.update(b.source_revisions)
        completed_revs = tuple(sorted(completed_revs_set))
        unrecorded_ids = tuple(
            b.batch_id for b in fresh_journal.batches if b.status in ('intent_logged', 'executing', 'interrupted_unknown')
        )

        updated = save_task_journal(
            replace(
                fresh_journal,
                task_state='manual_takeover',
                manual_takeover_at=_utc_now_iso(),
                manual_takeover_reason=sanitize_journal_summary(reason),
            ),
            tasks_dir=tasks_dir,
            expected_disk_revision=fresh_journal.journal_revision,
        )
        msg_extra = ''
        if conflict_downgraded_batches:
            if not live_wc_ok:
                msg_extra = f'；因实时工作副本核查失败，历史批次 {conflict_downgraded_batches} 未列入当前已完成修订，请人工复核'
            else:
                msg_extra = f'；因涉及当前未解决冲突，批次 {conflict_downgraded_batches} 未列入当前已完成修订，请优先核实冲突'
        return ManualTakeoverResult(
            task_id=updated.task_id,
            succeeded=True,
            corrupted_journal=False,
            message=(
                f'任务 {updated.task_id} 已正式转交人工接管（日志版本 v{updated.journal_revision}），'
                f'系统已立即作废所有旧回滚确认并停止后续自动写入{msg_extra}，请直接在 IDEA 或 TortoiseSVN 中核实处理现场。'
            ),
            dirty_paths=tuple(sorted(set(dirty_paths))),
            conflict_paths=tuple(sorted(set(conflict_paths))),
            completed_revisions=completed_revs,
            unrecorded_batch_ids=unrecorded_ids,
            journal=updated,
        )
    finally:
        lock.release()


def _collect_unconfirmed_rollback_paths(journal: MergeTaskJournal) -> set[str]:
    """P0-B：收集历次精准回滚中已发出执行意图但结果尚未确认的路径（含缺少逐项追踪字段的旧中断记录）。"""
    unconfirmed: set[str] = set()
    for rb in journal.rollback_records:
        if rb.in_flight_paths:
            unconfirmed.update(rb.in_flight_paths)
        elif not rb.in_flight_paths_tracked and rb.status in ('executing', 'interrupted'):
            # 对无法识别中断位置的旧记录采取保守保护：所有尚未登记成功或未跳过的计划项均交人工核实
            resolved = set(rb.reverted_paths) | set(rb.skipped_paths)
            unconfirmed.update(p for p in rb.planned_paths if p not in resolved)
    return unconfirmed


def _recheck_execution_unit_before_mutate(
    abs_wc: str,
    item: RollbackPreviewItem,
    aux_items: tuple[RollbackPreviewItem, ...],
    *,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[str, str] | None:
    """P0-B / P0-02：紧邻执行前核查单个回滚单元的主文件、冲突元数据与全部关联辅助材料；发现漂移返回 `(path, reason)`。"""
    ok_live, drift_reason = _verify_single_path_matches_preview(abs_wc, item, cancel_token=cancel_token)
    if not ok_live:
        return item.relative_path, drift_reason

    try:
        _, abs_target = resolve_safe_wc_path(abs_wc, item.relative_path)
    except CodeMergeSvnError as exc:
        return item.relative_path, f'执行前路径安全校验失败：{sanitize_journal_summary(str(exc))}'

    if aux_items or item.wc_item == 'conflicted' or item.wc_props == 'conflicted':
        try:
            live_aux_now = set(get_path_conflict_aux_files(
                abs_wc,
                abs_target,
                wc_item=item.wc_item,
                wc_props=item.wc_props,
                is_dir=(item.node_kind == 'dir'),
                cancel_token=cancel_token,
            ))
        except CodeMergeSvnError as exc:
            return item.relative_path, f'执行前重查冲突元数据失败，已保留整个冲突组：{sanitize_journal_summary(str(exc))}'

        expected_aux_set = {a.relative_path for a in aux_items}
        unexpected_live_aux = sorted(live_aux_now - expected_aux_set)
        if unexpected_live_aux:
            return (
                item.relative_path,
                f'执行前发现未纳入预览的新冲突辅助材料 {unexpected_live_aux}，已保留整个冲突组与后续项。',
            )

        for aux_it in aux_items:
            ok_aux, aux_reason = _verify_single_path_matches_preview(abs_wc, aux_it, cancel_token=cancel_token)
            if not ok_aux:
                return (
                    aux_it.relative_path,
                    f'冲突材料在执行前发生变化（{aux_reason}），已中止并保留主文件与整个冲突组',
                )
    return None
