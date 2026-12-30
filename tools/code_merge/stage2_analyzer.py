# -*- coding: utf-8 -*-
"""Stage 2 只读综合核查编排器（依赖预警 + 混合拆分 + 历史回退 + 可选内网只读模型辅助）。

严格只读：本模块绝不修改目标工作副本、绝不执行 SVN merge/update/commit/revert。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
import hashlib
import json
import os
import re
from typing import Callable

from tools.code_merge.dependency_check import analyze_dependencies
from tools.code_merge.diff_hunks import (
    ReadOnlyVirtualTargetFiles,
    STAGE2_LARGE_FILE_MAX_BYTES,
    assess_revision_split,
    compute_hunk_fingerprint,
    hunk_pre_lines,
    parse_unified_diff_bytes,
    validate_cumulative_config_files,
)
from tools.code_merge.history_check import check_revisions_history_and_reverts
from tools.code_merge.models import (
    CONFIG_TRIAGE_ACTIONS,
    CONFIRMABLE_LOGIC_RISK_CODES,
    ConfigTriageDecision,
    ConfigTriageItem,
    NON_CONFIRMABLE_LOGIC_RISK_CODES,
    RevisionHistoryFinding,
    RevisionSplitAssessment,
    Stage1PreflightReport,
    Stage2AnalysisReport,
    Stage2CoverageStats,
    Stage2ScanCache,
    SvnLogEntry,
    ValidationIssue,
    compute_logic_risk_confirmation_id,
    compute_preflight_snapshot_fingerprint,
)
from tools.code_merge.strict_model_channel import (
    StrictModelBoundaryError,
    post_strict_readonly_chat,
    redact_config_diff_lines,
    redact_model_text,
    redact_payload_for_model,
)
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    get_revision_diff_bytes,
    get_revision_log_entry,
    get_working_copy_snapshot,
    normalize_repo_rel_path,
)


def _validate_ai_advisory_json(
    raw_content: str,
    *,
    known_hunks_by_rev: dict[int, set[str]],
) -> tuple[tuple[str, ...], str]:
    """严格校验只读模型返回的 JSON 建议：拒绝未知版本、未知差异块或版本与差异块跨组错配。"""
    text = str(raw_content or '').strip()
    if not text:
        return (), '模型返回空内容'
    if text.startswith('```'):
        lines = [l for l in text.splitlines() if not l.strip().startswith('```')]
        text = '\n'.join(lines).strip()
    try:
        data = json.loads(text)
    except ValueError as exc:
        return (), f'模型返回非合法 JSON（已拒绝）：{exc}'
    if not isinstance(data, dict):
        return (), '模型返回顶层不是 JSON 对象（已拒绝）'

    raw_items = data.get('advisories')
    if not isinstance(raw_items, list):
        return (), '模型返回缺少合法的 advisories 列表（已拒绝）'

    notes: list[str] = []
    rejected = 0
    for item in raw_items:
        if not isinstance(item, dict):
            rejected += 1
            continue
        rev = item.get('revision')
        hunk_id = str(item.get('hunk_id') or '').strip()
        summary = str(item.get('summary') or '').strip()
        if not isinstance(rev, int) or isinstance(rev, bool) or rev not in known_hunks_by_rev:
            rejected += 1
            continue
        if hunk_id and hunk_id not in known_hunks_by_rev[rev]:
            # 严格核对 revision 与 hunk_id 必须同属一组，拒绝跨版本拼装引用
            rejected += 1
            continue
        if not summary:
            continue
        loc = hunk_id or f'r{rev}'
        notes.append(f'[{loc}] {summary}')

    if rejected:
        notes.append(f'（已自动拒绝模型输出的 {rejected} 条未知路径/跨版本错配/越界建议）')
    return tuple(notes), ''


def _validate_config_triage_decisions(
    *,
    config_items: list[ConfigTriageItem],
    config_decisions: dict[str, ConfigTriageDecision],
    approved_hunks_by_rev: dict[int, set[str]],
) -> tuple[list[ValidationIssue], tuple[ConfigTriageDecision, ...]]:
    """严格核验配置文件人工裁决：必须明确处理方式并强绑定版本、文件、批准差异块与目标快照。"""
    issues: list[ValidationIssue] = []
    accepted: list[ConfigTriageDecision] = []

    for cfg in config_items:
        dec = config_decisions.get(cfg.item_id)
        if dec is None:
            issues.append(ValidationIssue(
                code='CONFIG_TRIAGE_REQUIRED',
                severity='block',
                message=cfg.summary,
                detail=cfg.relative_path,
            ))
            continue

        if dec.action not in CONFIG_TRIAGE_ACTIONS:
            issues.append(ValidationIssue(
                code='CONFIG_TRIAGE_INVALID',
                severity='block',
                message=f'r{cfg.revision} 配置文件 {cfg.relative_path} 裁决动作非法（{dec.action}），请重新裁决。',
                detail=cfg.relative_path,
            ))
            continue

        if dec.action == 'defer':
            issues.append(ValidationIssue(
                code='CONFIG_TRIAGE_DEFERRED',
                severity='block',
                message=f'r{cfg.revision} 配置文件 {cfg.relative_path} 已标记「暂缓处理」，阻止进入执行阶段。',
                detail=cfg.relative_path,
            ))
            continue

        # P2-02：目标配置文件快照指纹不可靠（非 __MISSING__ 的哨兵标记）时，严禁复用旧裁决
        if (
            cfg.target_snapshot_sha256.startswith('__')
            and cfg.target_snapshot_sha256 != '__MISSING__'
        ):
            issues.append(ValidationIssue(
                code='CONFIG_TRIAGE_SNAPSHOT_UNRELIABLE',
                severity='block',
                message=f'r{cfg.revision} 配置文件 {cfg.relative_path} 无法生成可靠的目标内容指纹（{cfg.target_snapshot_sha256}），禁止复用旧裁决。',
                detail=cfg.relative_path,
            ))
            continue

        # 绑定校验：版本、路径、目标快照与源差异快照任一变化，旧裁决立即失效
        if (
            dec.revision != cfg.revision
            or dec.relative_path != cfg.relative_path
            or (cfg.target_snapshot_sha256 and dec.target_snapshot_sha256 != cfg.target_snapshot_sha256)
            or (cfg.source_diff_sha256 and dec.source_diff_sha256 != cfg.source_diff_sha256)
        ):
            issues.append(ValidationIssue(
                code='CONFIG_TRIAGE_STALE',
                severity='block',
                message=f'r{cfg.revision} 配置文件 {cfg.relative_path} 的目标内容或源差异已变化，旧裁决已失效，请重新裁决。',
                detail=cfg.relative_path,
            ))
            continue

        cfg_hunk_set = set(cfg.hunk_ids)
        actual_approved = tuple(
            hid for hid in cfg.hunk_ids
            if hid in approved_hunks_by_rev.get(cfg.revision, set())
        )
        dec_approved = tuple(dec.approved_hunk_ids)

        if dec.action == 'keep_target':
            if dec_approved or actual_approved:
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_STALE',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 裁决为「保留目标配置」，'
                        '但当前仍有已勾选的差异块未排除，请重新核实配置裁决。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
        elif dec.action == 'merge_all':
            if set(dec_approved) != cfg_hunk_set or set(actual_approved) != cfg_hunk_set:
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_STALE',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 裁决为「确认整体合入」，'
                        '但差异块勾选范围已发生变化，旧裁决已失效，请重新裁决。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
        elif dec.action == 'merge_selected_hunks':
            if (
                not dec_approved
                or not set(dec_approved).issubset(cfg_hunk_set)
                or set(dec_approved) != set(actual_approved)
            ):
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_STALE',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 裁决为「合入指定新增项」，'
                        '但批准差异块集合为空或与当前勾选不一致，旧裁决已失效，请重新裁决。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
            # P1-04 / Round 3-6 / P1-03 硬校验：「合入指定新增项」仅允许批准经目标键与重复键检查确认的纯新增差异块（add_only）！
            disallowed_mixed = [hid for hid in dec_approved if cfg.kind_of_hunk(hid) == 'mixed_env_and_add']
            disallowed_mod = [hid for hid in dec_approved if cfg.kind_of_hunk(hid) == 'modify_or_delete']
            disallowed_conflict = [
                hid for hid in dec_approved
                if cfg.kind_of_hunk(hid) in ('target_key_conflict', 'mixed_existing_and_add')
            ]
            disallowed_uncertain = [hid for hid in dec_approved if cfg.kind_of_hunk(hid) == 'scope_uncertain']
            disallowed_same = [hid for hid in dec_approved if cfg.kind_of_hunk(hid) == 'already_exists_same']
            disallowed_other = [
                hid for hid in dec_approved
                if cfg.kind_of_hunk(hid) not in (
                    'add_only',
                    'mixed_env_and_add',
                    'modify_or_delete',
                    'target_key_conflict',
                    'mixed_existing_and_add',
                    'scope_uncertain',
                    'already_exists_same',
                )
            ]
            if disallowed_mixed:
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_ENV_MOD_FORBIDDEN',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 的差异块 {", ".join(disallowed_mixed)} '
                        '同时混入已有环境配置修改与新增项，无法自动拆分，须暂停人工处理。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
            if disallowed_mod:
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_ENV_MOD_FORBIDDEN',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 裁决为「合入指定新增项」，'
                        f'但包含修改/删除已有环境配置的差异块（{", ".join(disallowed_mod)}），已拦截。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
            if disallowed_conflict:
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_KEY_CONFLICT',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 的差异块 {", ".join(disallowed_conflict)} '
                        '新增的配置键在目标文件中已存在且值不同，禁止按纯新增合入；请改选「保留目标配置」或人工裁决。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
            if disallowed_uncertain:
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_SCOPE_UNCERTAIN',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 的差异块 {", ".join(disallowed_uncertain)} '
                        '无法可靠确定配置层级或作用域，已暂停自动判断，请人工核实处理。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue
            if disallowed_same or disallowed_other:
                bad_hids = disallowed_same + disallowed_other
                issues.append(ValidationIssue(
                    code='CONFIG_TRIAGE_ENV_MOD_FORBIDDEN',
                    severity='block',
                    message=(
                        f'r{cfg.revision} 配置文件 {cfg.relative_path} 的差异块 {", ".join(bad_hids)} '
                        '不属于可新增的差异块（目标已存在相同配置或类型不可确认），请重新裁决。'
                    ),
                    detail=cfg.relative_path,
                ))
                continue

        accepted.append(dec)

    return issues, tuple(accepted)


def run_stage2_readonly_analysis(
    *,
    preflight_report: Stage1PreflightReport,
    source_log_entries: list[SvnLogEntry] | None = None,
    excluded_hunk_ids: set[str] | frozenset[str] = frozenset(),
    confirmed_revert_revs: set[int] | frozenset[int] = frozenset(),
    confirmed_revert_bindings: dict[int, tuple] | None = None,
    confirmed_logic_risk_ids: set[str] | frozenset[str] = frozenset(),
    confirmed_logic_risk_bindings: dict[str, tuple[str, str, str, str]] | None = None,
    confirmed_suspected_ids: set[str] | frozenset[str] = frozenset(),
    config_decisions: dict[str, ConfigTriageDecision] | None = None,
    model_profile: dict | None = None,
    allowed_model_hosts: tuple[str, ...] = (),
    approved_model_ids: tuple[str, ...] = (),
    ai_requested: bool = False,
    model_auth_provider: Callable[[], tuple[dict | None, tuple[str, ...], tuple[str, ...], bool]] | None = None,
    model_resolver: Callable | None = None,
    max_unselected_revs: int = 80,
    max_target_files: int = 4000,
    max_target_file_bytes: int = 512 * 1024,
    max_selected_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES,
    scan_timeout_seconds: float = 15.0,
    history_limit: int = 80,
    max_target_diff_inspections: int = 25,
    scan_cache: Stage2ScanCache | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> Stage2AnalysisReport:
    """在 Stage 1 预检通过后执行全量只读 Stage 2 深度核查。"""
    pf_snap_fp = compute_preflight_snapshot_fingerprint(preflight_report)
    pf_wc_rev = int(preflight_report.target_wc_snapshot.info.revision) if preflight_report.target_wc_snapshot is not None else 0
    pf_repo_uuid = (
        preflight_report.target_wc_snapshot.info.repo_uuid
        if preflight_report.target_wc_snapshot is not None
        else (preflight_report.target_remote_info.repo_uuid if preflight_report.target_remote_info is not None else '')
    )
    pf_src_rev = int(preflight_report.source_info.revision) if preflight_report.source_info is not None else 0

    if not preflight_report.passed or preflight_report.source_info is None or preflight_report.target_remote_info is None:
        return Stage2AnalysisReport(
            project_id=preflight_report.project_id,
            direction_id=preflight_report.direction_id,
            source_url=preflight_report.source_url,
            target_url=preflight_report.target_url,
            target_wc_path=preflight_report.target_wc_path,
            selected_revisions=preflight_report.selected_revisions,
            blocking_issues=preflight_report.blocking_issues or (
                ValidationIssue(
                    code='STAGE1_PREFLIGHT_REQUIRED',
                    severity='block',
                    message='Stage 1 预检尚未通过，禁止进入 Stage 2 深度核查。',
                ),
            ),
            warnings=preflight_report.warnings,
            target_wc_revision=pf_wc_rev,
            target_repo_uuid=pf_repo_uuid,
            source_head_revision=pf_src_rev,
            preflight_snapshot_fingerprint=pf_snap_fp,
        )

    source_info = preflight_report.source_info
    target_info = preflight_report.target_remote_info
    source_rel = normalize_repo_rel_path(source_info.relative_url)
    target_rel = normalize_repo_rel_path(target_info.relative_url)
    log_by_rev = {entry.revision: entry for entry in (source_log_entries or [])}

    # Round 3-2 / P2-01：每次深度核查与续查前强制实时核验目标工作副本本地与远端状态（仅按目标分支本身变更判定，不受同仓其他项目提交误伤）
    try:
        live_wc = get_working_copy_snapshot(
            preflight_report.target_wc_path,
            check_remote=True,
            cancel_token=cancel_token,
        )
    except CodeMergeSvnError as exc:
        if scan_cache is not None:
            scan_cache.reset_all()
        return Stage2AnalysisReport(
            project_id=preflight_report.project_id,
            direction_id=preflight_report.direction_id,
            source_url=preflight_report.source_url,
            target_url=preflight_report.target_url,
            target_wc_path=preflight_report.target_wc_path,
            selected_revisions=preflight_report.verified_revisions,
            blocking_issues=(
                ValidationIssue(
                    code='TARGET_WC_LIVE_CHECK_FAILED',
                    severity='block',
                    message=f'核查前实时校验目标工作副本状态失败（已作废缓存）：{exc}',
                    detail=exc.stderr_text,
                ),
            ),
            warnings=preflight_report.warnings,
        )

    if not live_wc.remote_check_performed:
        if scan_cache is not None:
            scan_cache.reset_all()
        return Stage2AnalysisReport(
            project_id=preflight_report.project_id,
            direction_id=preflight_report.direction_id,
            source_url=preflight_report.source_url,
            target_url=preflight_report.target_url,
            target_wc_path=preflight_report.target_wc_path,
            selected_revisions=preflight_report.verified_revisions,
            blocking_issues=(
                ValidationIssue(
                    code='TARGET_WC_LIVE_CHECK_FAILED',
                    severity='block',
                    message=f'核查前无法核实远端目标分支最新状态（已作废缓存）：{live_wc.remote_check_error or "远端状态检查未完成"}',
                    detail=preflight_report.target_wc_path,
                ),
            ),
            warnings=preflight_report.warnings,
        )

    wc_drift_reasons: list[str] = []
    pf_wc = preflight_report.target_wc_snapshot
    if live_wc.remote_behind:
        wc_drift_reasons.append(
            f'远端目标分支在预检后已有 {len(live_wc.remote_changes)} 项新提交或属性变更，本地工作副本尚未更新'
        )
    if live_wc.has_local_changes:
        wc_drift_reasons.append('存在未提交的本地修改（可能经由 IDEA 或外部工具修改）')
    if live_wc.has_conflicts:
        wc_drift_reasons.append('目标工作副本存在未解决冲突')
    if live_wc.has_switched:
        wc_drift_reasons.append('目标工作副本存在被切换（switched）的路径')
    if live_wc.has_mixed_revisions:
        wc_drift_reasons.append('目标工作副本存在混合修订号')
    if live_wc.sparse_entries or live_wc.has_incomplete:
        wc_drift_reasons.append('目标工作副本检出深度不完整或存在稀疏/排除目录')
    if pf_wc is not None:
        if live_wc.info.url != pf_wc.info.url:
            wc_drift_reasons.append(f'目标分支地址已变化（{pf_wc.info.url} -> {live_wc.info.url}）')
        if live_wc.info.repo_uuid != pf_wc.info.repo_uuid:
            wc_drift_reasons.append('目标仓库 UUID 已变化')
        if live_wc.info.revision != pf_wc.info.revision:
            wc_drift_reasons.append(
                f'目标工作副本基准修订号已变化（r{pf_wc.info.revision} -> r{live_wc.info.revision}，可能被其他 SVN 客户端更新）'
            )
    else:
        if live_wc.info.url != target_info.url:
            wc_drift_reasons.append('目标工作副本地址与目标分支不一致')
        if live_wc.info.repo_uuid != target_info.repo_uuid:
            wc_drift_reasons.append('目标工作副本仓库 UUID 与目标分支不一致')

    if wc_drift_reasons:
        if scan_cache is not None:
            scan_cache.reset_all()
        return Stage2AnalysisReport(
            project_id=preflight_report.project_id,
            direction_id=preflight_report.direction_id,
            source_url=preflight_report.source_url,
            target_url=preflight_report.target_url,
            target_wc_path=preflight_report.target_wc_path,
            selected_revisions=preflight_report.verified_revisions,
            blocking_issues=(
                ValidationIssue(
                    code='TARGET_WC_CHANGED_SINCE_PREFLIGHT',
                    severity='block',
                    message=(
                        f'目标工作副本在预检后发生变化（{"；".join(wc_drift_reasons)}），'
                        '原有预检快照、续查缓存及相关审批已作废，请恢复干净状态后重新执行 Stage 1 预检。'
                    ),
                    detail=preflight_report.target_wc_path,
                ),
            ),
            warnings=preflight_report.warnings,
        )

    # P1-05 / Round 3-2：核验可续扫缓存的快照键；目标/源/选版任一变化立即彻底重置缓存，确保绝不复用过期扫描结果
    wc_snap_rev = live_wc.info.revision
    expected_cache_key = (
        source_info.url,
        source_info.revision,
        preflight_report.target_wc_path,
        wc_snap_rev,
        target_info.revision,
        preflight_report.verified_revisions,
    )
    if scan_cache is not None and scan_cache.cache_key != expected_cache_key:
        scan_cache.reset_all(expected_cache_key)

    blocking_issues: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = list(preflight_report.warnings)
    all_coverage_gaps: list[str] = []

    # 1. P1-01 统一按版本升序解析原始差异块并在共享虚拟目标上逐块顺序模拟，保证拆分校验、历史核查、依赖分析与 UI 展示完全一致
    split_assessments: list[RevisionSplitAssessment] = []
    all_config_items: list[ConfigTriageItem] = []
    verified_entries_by_rev: dict[int, SvnLogEntry] = dict(log_by_rev)
    pre_hunk_contexts: dict[str, tuple[str | None, int | None, int]] = {}
    virtual_wc = ReadOnlyVirtualTargetFiles(
        preflight_report.target_wc_path,
        max_file_bytes=max_selected_file_bytes,
    )

    for rev in preflight_report.verified_revisions:
        entry = verified_entries_by_rev.get(rev)
        if entry is None:
            try:
                entry = get_revision_log_entry(
                    source_info.url,
                    rev,
                    peg_revision=source_info.revision,
                    cancel_token=cancel_token,
                )
                if entry is not None:
                    verified_entries_by_rev[rev] = entry
            except CodeMergeSvnError as exc:
                blocking_issues.append(ValidationIssue(
                    code='LOG_READ_FAILED',
                    severity='block',
                    message=f'读取已选修订 r{rev} 提交日志失败：{exc}',
                    detail=exc.stderr_text,
                ))
                continue

        file_actions: dict[str, str] = {}
        if entry is not None:
            for cp in entry.changed_paths:
                cp_norm = normalize_repo_rel_path(cp.path)
                if cp_norm.startswith(source_rel + '/'):
                    rel_f = cp_norm[len(source_rel) + 1:]
                    file_actions[rel_f] = cp.action
        try:
            raw_diff = get_revision_diff_bytes(
                source_info.url,
                rev,
                peg_revision=source_info.revision,
                cancel_token=cancel_token,
            )
            patches = parse_unified_diff_bytes(
                raw_diff,
                revision=rev,
                repo_uuid=source_info.repo_uuid,
                file_actions=file_actions,
            )
        except CodeMergeSvnError as exc:
            blocking_issues.append(ValidationIssue(
                code='DIFF_READ_FAILED',
                severity='block',
                message=f'读取已选修订 r{rev} 原始差异失败：{exc}',
                detail=exc.stderr_text,
            ))
            continue

        assessment = assess_revision_split(
            revision=rev,
            patches=patches,
            target_wc_path=preflight_report.target_wc_path,
            excluded_hunk_ids=excluded_hunk_ids,
            log_entry=entry,
            source_rel_path=source_rel,
            virtual_wc=virtual_wc,
            max_file_bytes=max_selected_file_bytes,
        )
        split_assessments.append(assessment)
        all_config_items.extend(assessment.config_items)

        # 推进共享逐块内存模拟（单块 already_present 单独跳过，其余精确匹配块照常应用给下一版本）
        approved_rev_set = set(assessment.approved_hunk_ids)
        approved_rev_hunks = [
            h for p in patches if not p.is_binary and not p.parse_error for h in p.hunks if h.hunk_id in approved_rev_set
        ]
        # 在模拟应用当前版本之前捕获目标文件上下文，供后续逻辑破坏核查识别提前放行/绕过原有校验
        match_by_hid = {m.hunk_id: m for m in assessment.hunk_matches}
        for h in approved_rev_hunks:
            m = match_by_hid.get(h.hunk_id)
            pre_txt = virtual_wc.get_simulated_text(h.relative_path)
            start_line = m.match_lines[0] if (m is not None and m.status == 'exact_match_ready' and m.match_lines) else None
            pre_hunk_contexts[h.hunk_id] = (pre_txt, start_line, len(hunk_pre_lines(h)))
        if approved_rev_hunks:
            sim_overlaps = virtual_wc.apply_approved_hunks(approved_rev_hunks)
            for ov_hid, ov_reason in sim_overlaps.items():
                if not any(ov_hid in r for r in assessment.inseparable_reasons):
                    blocking_issues.append(ValidationIssue(
                        code='SIMULATION_OVERLAPPING_HUNKS',
                        severity='block',
                        message=ov_reason,
                        detail=f'r{rev}',
                    ))

        for reason in assessment.inseparable_reasons:
            if '差异解析' in reason or '疑似差异截断' in reason or '解析差异动作' in reason:
                code = 'DIFF_PARSE_INCOMPLETE'
            elif 'file_too_large' in reason:
                code = 'SELECTED_FILE_TOO_LARGE'
            elif 'overlapping_hunks' in reason:
                code = 'SIMULATION_OVERLAPPING_HUNKS'
            else:
                code = 'SPLIT_INSEPARABLE'
            blocking_issues.append(ValidationIssue(
                code=code,
                severity='block',
                message=reason,
                detail=f'r{rev}',
            ))

    split_tuple = tuple(split_assessments)
    assessment_by_rev = {a.revision: a for a in split_tuple}
    live_wc_target_key = f'{live_wc.info.url}@r{live_wc.info.revision}'

    # 2. 逐块历史合并记录、统一顺序模拟结果与重载安全回退证据核查
    history_findings, hist_gaps, can_cont_hist = check_revisions_history_and_reverts(
        source_rel_path=source_rel,
        target_url=preflight_report.target_url,
        target_rel_path=target_rel,
        target_wc_path=preflight_report.target_wc_path,
        split_assessments=split_tuple,
        log_entries_by_rev=verified_entries_by_rev,
        source_url=source_info.url,
        history_limit=history_limit,
        max_diff_inspections=max_target_diff_inspections,
        scan_cache=scan_cache,
        precomputed_matches=True,
        cancel_token=cancel_token,
    )
    all_coverage_gaps.extend(hist_gaps)

    # 2.4 核验用户明确排除的差异块身份仍存在于对应版本当前解析结果中，防止差异变化时静默恢复全选
    parsed_hunk_ids = {
        h.hunk_id
        for sa in split_tuple
        for fp in sa.files
        for h in fp.hunks
    }
    for exc_id in sorted(excluded_hunk_ids):
        rev_part, sep, _rest = str(exc_id or '').partition(':')
        if not sep or not rev_part.startswith('r') or not (rev_part[1:].isascii() and rev_part[1:].isdigit()):
            continue
        exc_rev = int(rev_part[1:])
        if exc_rev in assessment_by_rev and exc_id not in parsed_hunk_ids:
            blocking_issues.append(ValidationIssue(
                code='EXCLUDED_HUNK_ID_UNVERIFIED',
                severity='block',
                message=(
                    f'已排除的差异块 `{exc_id}` 在当前重新解析的差异中无法匹配确认，'
                    '已暂停以防自动恢复整版合入，请重新核对并选择差异块。'
                ),
                detail=exc_id,
            ))

    # 2.5 仅对实际拟应用的差异块做原有业务逻辑保护核查（已合入/已存在/已排除块不再阻断或误报）
    logic_risk_issues = list(assess_target_logic_risks(
        split_tuple,
        history_findings=history_findings,
        pre_hunk_contexts=pre_hunk_contexts,
        target_wc_path=preflight_report.target_wc_path,
        repo_uuid=pf_repo_uuid,
    ))
    # Stage 3B S3B-1：纯净未合入整版修订的纯文本上下文分叉生成可勾选 NATIVE_MERGE_CONFLICT_POSSIBLE（绑定目标快照 + 源差异指纹）
    raw_cfg_decisions = dict(config_decisions or {})
    for hf in history_findings:
        if hf.status != 'not_merged_conflict_possible':
            continue
        sa_cur = assessment_by_rev.get(hf.revision)
        has_partial_cfg_for_rev = any(
            int(dec.revision) == int(hf.revision) and dec.action in ('keep_target', 'defer', 'merge_selected_hunks')
            for dec in raw_cfg_decisions.values()
        )
        if sa_cur is None or sa_cur.is_partial or sa_cur.excluded_hunk_ids or has_partial_cfg_for_rev:
            blocking_issues.append(ValidationIssue(
                code='NATIVE_MERGE_PARTIAL_DISALLOWED',
                severity='block',
                message=(
                    f'r{hf.revision} 存在上下文分叉且同时排除了部分差异块/配置项，无法整版执行 `svn merge --accept postpone`，'
                    '请取消部分排除或转 IDEA/TortoiseSVN 人工合并。'
                ),
                detail=f'r{hf.revision}',
            ))
            continue
        h_map = {h.hunk_id: h for fp in sa_cur.files for h in fp.hunks}
        for hid in hf.diverged_hunk_ids:
            h_obj = h_map.get(hid)
            if h_obj is None:
                continue
            pre_ctx_tuple = pre_hunk_contexts.get(hid)
            pre_txt = pre_ctx_tuple[0] if pre_ctx_tuple is not None else None
            target_sha = _compute_full_target_sha256(preflight_report.target_wc_path, h_obj.relative_path, pre_txt)
            source_fp = compute_hunk_fingerprint(
                repo_uuid=pf_repo_uuid,
                revision=hf.revision,
                relative_path=h_obj.relative_path,
                raw_lines=h_obj.raw_lines,
                old_no_newline=bool(getattr(h_obj, 'old_no_newline', False)),
                new_no_newline=bool(getattr(h_obj, 'new_no_newline', False)),
            )
            cid = compute_logic_risk_confirmation_id(
                hunk_id=hid,
                issue_code='NATIVE_MERGE_CONFLICT_POSSIBLE',
                target_snapshot_sha256=target_sha,
                source_diff_fingerprint=source_fp,
            )
            logic_risk_issues.append(ValidationIssue(
                code='NATIVE_MERGE_CONFLICT_POSSIBLE',
                severity='block',
                message=(
                    f'r{hf.revision} `{h_obj.relative_path}` 目标分支对应位置已有上下文改动，'
                    '开始合并后将执行 SVN 三方合并并在冲突处暂停由人工或 AI 辅助处理。'
                ),
                detail=hid,
                confirmable=True,
                confirmation_id=cid,
                risk_hunk_id=hid,
                target_snapshot_sha256=target_sha,
                source_diff_fingerprint=source_fp,
            ))

    accepted_logic_ids: set[str] = set()
    accepted_logic_bindings: set[tuple[str, str, str, str]] = set()
    req_logic_ids = {str(x) for x in (confirmed_logic_risk_ids or ()) if str(x).strip()}
    req_logic_bindings = dict(confirmed_logic_risk_bindings or {})
    for issue in logic_risk_issues:
        if issue.severity == 'block':
            blocking_issues.append(issue)
            if issue.confirmable and issue.confirmation_id in req_logic_ids:
                live_tuple = (
                    issue.risk_hunk_id,
                    issue.code,
                    issue.target_snapshot_sha256,
                    issue.source_diff_fingerprint,
                )
                bound = req_logic_bindings.get(issue.confirmation_id)
                if bound is None or tuple(bound) == live_tuple:
                    accepted_logic_ids.add(issue.confirmation_id)
                    accepted_logic_bindings.add(live_tuple)
        else:
            warnings.append(issue)

    for hf in history_findings:
        if hf.status == 'reverted_confirmed':
            if hf.revision not in confirmed_revert_revs:
                blocking_issues.append(ValidationIssue(
                    code='REVERT_CONFIRMATION_REQUIRED',
                    severity='block',
                    message=hf.summary,
                    detail='；'.join(hf.evidence[:4]),
                ))
            else:
                # P1-01：强制要求同时具备确认记录与有效绑定；缺少绑定字典或绑定项漂移一律拒绝放行
                sa_cur = assessment_by_rev.get(hf.revision)
                expected_binding = (
                    tuple(sa_cur.approved_hunk_ids) if sa_cur is not None else (),
                    live_wc_target_key,
                    hf.first_merge_rev,
                    hf.revert_rev,
                    tuple(hf.reverted_hunk_ids),
                )
                actual_binding = (confirmed_revert_bindings or {}).get(hf.revision)
                if actual_binding != expected_binding:
                    blocking_issues.append(ValidationIssue(
                        code='REVERT_CONFIRMATION_STALE',
                        severity='block',
                        message=(
                            f'r{hf.revision} 缺少有效的人工回退确认绑定，或批准差异块范围/目标快照/回退证据已发生变化，'
                            '旧确认已失效，请重新核实并确认。'
                        ),
                        detail=f'r{hf.revision}',
                    ))
        elif hf.status in ('needs_verification', 'history_incomplete'):
            blocking_issues.append(ValidationIssue(
                code='HISTORY_VERIFICATION_REQUIRED',
                severity='block',
                message=hf.summary,
                detail='；'.join(hf.evidence[:4]),
            ))
        # 无论是否已确认回退，只要同版还存在任何未核实差异块或非文本项，必须独立阻塞
        if hf.unverifiable_items and hf.status == 'reverted_confirmed':
            blocking_issues.append(ValidationIssue(
                code='HISTORY_UNVERIFIED_HUNKS_REMAIN',
                severity='block',
                message=f'r{hf.revision} 仍有未核实差异/非文本项：{"；".join(hf.unverifiable_items[:3])}',
                detail=f'r{hf.revision}',
            ))

    # 3. 证据分级前置依赖预警（跨版本净增量 + 最终模拟文件存留校验 + 三态源缓存 + 大仓可续扫）
    dep_findings, scanned_n, skipped_n, unsel_n, dep_gaps, can_cont_deps, dep_cont_note = analyze_dependencies(
        source_url=source_info.url,
        source_repo_uuid=source_info.repo_uuid,
        source_rel_path=source_rel,
        target_wc_path=preflight_report.target_wc_path,
        split_assessments=split_tuple,
        source_peg_revision=source_info.revision,
        max_unselected_revs=max_unselected_revs,
        max_target_files=max_target_files,
        max_target_file_bytes=max_target_file_bytes,
        max_source_file_bytes=max_selected_file_bytes,
        timeout_seconds=scan_timeout_seconds,
        simulated_files=virtual_wc.export_simulated_texts(),
        scan_cache=scan_cache,
        cancel_token=cancel_token,
    )
    all_coverage_gaps.extend(dep_gaps)

    can_continue_scan = bool(can_cont_hist or can_cont_deps)
    cont_parts = [p for p in (dep_cont_note, '目标分支近期历史待续扫' if can_cont_hist else '') if p]
    continuation_summary = '；'.join(cont_parts)

    for df in dep_findings:
        if df.grade == 'definite_missing':
            blocking_issues.append(ValidationIssue(
                code='DEPENDENCY_DEFINITE_MISSING',
                severity='block',
                message=df.message,
                detail='；'.join(df.evidence[:3]),
            ))
        elif df.grade == 'suspected' and df.finding_id not in confirmed_suspected_ids:
            warnings.append(ValidationIssue(
                code='SUSPECTED_DEPENDENCY_UNCONFIRMED',
                severity='warning',
                message=df.message,
                detail='；'.join(df.evidence[:3]),
            ))

    # 4. 配置项预检结构化裁决门禁（强绑定版本/文件/批准差异块/流式目标快照 + 多版本累计重复键终检）
    approved_hunks_by_rev = {a.revision: set(a.approved_hunk_ids) for a in split_tuple}
    cfg_issues, accepted_cfg_decisions = _validate_config_triage_decisions(
        config_items=all_config_items,
        config_decisions=dict(config_decisions or {}),
        approved_hunks_by_rev=approved_hunks_by_rev,
    )
    blocking_issues.extend(cfg_issues)
    blocking_issues.extend(
        validate_cumulative_config_files(
            virtual_wc=virtual_wc,
            config_items=all_config_items,
            approved_hunks_by_rev=approved_hunks_by_rev,
        )
    )

    # 5. P1-07：发送前终检取消状态与实时授权 -> 结构化脱敏（fail-closed）-> 严格通道发送
    ai_status = 'not_run'
    ai_model = ''
    ai_reason = '未配置或未启用项目获准的内网/本机模型（本次仅执行只读静态核查）'
    ai_notes: tuple[str, ...] = ()

    live_profile = model_profile
    live_allowed_hosts = allowed_model_hosts
    live_approved_ids = approved_model_ids
    live_ai_requested = ai_requested

    if cancel_token is not None and cancel_token.cancelled:
        ai_status = 'not_run'
        ai_reason = '任务已取消，已中止向模型发送请求。'
    else:
        auth_blocked = False
        if model_auth_provider is not None:
            # Round 3-5：发送前强制实时核验项目授权与模型配置；配置损坏/丢失/撤销/变更一律 fail-closed 停发，绝不回退旧授权
            try:
                live_profile, live_allowed_hosts, live_approved_ids, live_ai_requested = model_auth_provider()
            except StrictModelBoundaryError as exc:
                auth_blocked = True
                if exc.code == 'MODEL_CANCELLED':
                    ai_status = 'not_run'
                    ai_reason = str(exc)
                else:
                    ai_status = 'blocked_by_boundary'
                    ai_reason = str(exc)
                    all_coverage_gaps.append(f'只读 AI 辅助被模型安全边界拦截（{exc.code}）：{exc}')
            except Exception as exc:
                auth_blocked = True
                ai_status = 'blocked_by_boundary'
                ai_reason = f'发送前实时核验模型授权发生异常（已安全停发）：{exc}'
                all_coverage_gaps.append(f'只读 AI 辅助被模型安全边界拦截（MODEL_AUTH_CHECK_ERROR）：{ai_reason}')

        if not auth_blocked and (live_profile is not None or live_ai_requested):
            known_hunks_by_rev: dict[int, set[str]] = {
                a.revision: {h.hunk_id for p in a.files for h in p.hunks}
                for a in split_tuple
            }
            revisions_payload = []
            for a in split_tuple:
                hunks_payload = []
                for p in a.files:
                    for h in p.hunks:
                        snippet_lines = h.raw_lines[:40]
                        if h.is_config_file:
                            safe_preview = redact_config_diff_lines(
                                snippet_lines,
                                relative_path=h.relative_path,
                                for_model=True,
                            ).text
                        else:
                            safe_preview = redact_model_text('\n'.join(snippet_lines)).text
                        hunks_payload.append({
                            'hunk_id': h.hunk_id,
                            'path': h.relative_path,
                            'is_config_file': h.is_config_file,
                            'added_count': len(h.added_lines),
                            'removed_count': len(h.removed_lines),
                            'preview': safe_preview,
                        })
                revisions_payload.append({
                    'revision': a.revision,
                    'hunks': hunks_payload,
                })

            payload_summary = {
                'revisions': revisions_payload,
                'suspected_dependencies': [
                    {'symbol': df.symbol, 'revision': df.revision, 'hunk_id': df.hunk_id, 'category': df.category}
                    for df in dep_findings
                    if df.grade == 'suspected'
                ],
            }
            redacted_payload_obj, _ = redact_payload_for_model(payload_summary)
            try:
                resp = post_strict_readonly_chat(
                    live_profile,
                    system_prompt=(
                        '请仅针对给定的已选版本与原始差异块编号输出 JSON：'
                        '{"advisories": [{"revision": 101, "hunk_id": "r101:path#H1", "summary": "..."}]}。'
                        '不得补选版本，不得改写代码，不得编造未知路径或跨版本混用差异块编号。'
                    ),
                    user_payload=json.dumps(redacted_payload_obj, ensure_ascii=False),
                    allowed_hosts=live_allowed_hosts,
                    approved_model_ids=live_approved_ids,
                    resolver=model_resolver,
                    cancel_token=cancel_token,
                )
                ai_model = resp['endpoint'].model
                notes, parse_err = _validate_ai_advisory_json(
                    resp.get('content', ''),
                    known_hunks_by_rev=known_hunks_by_rev,
                )
                if parse_err:
                    ai_status = 'error'
                    ai_reason = parse_err
                    all_coverage_gaps.append(f'只读 AI 辅助输出校验未通过：{parse_err}')
                else:
                    ai_status = 'completed'
                    ai_reason = f'已完成只读模型核查（{ai_model}），输出 {len(notes)} 条受控建议'
                    ai_notes = notes
            except StrictModelBoundaryError as exc:
                if exc.code == 'MODEL_CANCELLED':
                    ai_status = 'not_run'
                    ai_reason = str(exc)
                else:
                    ai_status = 'blocked_by_boundary'
                    ai_reason = str(exc)
                    all_coverage_gaps.append(f'只读 AI 辅助被模型安全边界拦截（{exc.code}）：{exc}')

    coverage = Stage2CoverageStats(
        target_files_scanned=scanned_n,
        target_files_skipped=skipped_n,
        unselected_revs_inspected=unsel_n,
        ai_advisory_status=ai_status,
        ai_advisory_model=ai_model,
        ai_advisory_reason=ai_reason,
        coverage_gaps=tuple(all_coverage_gaps),
        can_continue_scan=can_continue_scan,
        continuation_summary=continuation_summary,
    )

    return Stage2AnalysisReport(
        project_id=preflight_report.project_id,
        direction_id=preflight_report.direction_id,
        source_url=preflight_report.source_url,
        target_url=preflight_report.target_url,
        target_wc_path=preflight_report.target_wc_path,
        selected_revisions=preflight_report.verified_revisions,
        split_assessments=split_tuple,
        history_findings=history_findings,
        dependency_findings=dep_findings,
        config_items=tuple(all_config_items),
        ai_advisory_notes=ai_notes,
        coverage=coverage,
        blocking_issues=tuple(blocking_issues),
        warnings=tuple(warnings),
        confirmed_suspected_ids=tuple(sorted(confirmed_suspected_ids)),
        confirmed_logic_risk_ids=tuple(sorted(accepted_logic_ids)),
        confirmed_logic_risk_bindings=tuple(sorted(accepted_logic_bindings)),
        config_decisions=accepted_cfg_decisions,
        target_wc_revision=int(live_wc.info.revision),
        target_repo_uuid=live_wc.info.repo_uuid,
        source_head_revision=int(source_info.revision),
        preflight_snapshot_fingerprint=pf_snap_fp,
    )


_LOGIC_GUARD_LINE_RE = re.compile(
    r'(?i)(?:\b(?:if|else|return|throw|raise|assert|filter|check|valid(?:ate)?|verify|auth|perm(?:ission)?|'
    r'role|tenant|org|dept|comcode|company|where|and|or|having|limit)\b|'
    r'\b(?:check|valid(?:ate)?|verify|filter|auth|perm|assert|guard|ensure|require|audit)[A-Za-z0-9_]*\s*\(|'
    r'机构|部门|权限|校验|过滤|拦截|风控|金额|保费)'
)
_LOGIC_PROTECTED_TARGET_RE = re.compile(
    r'(?i)(?:\b(?:if|else|switch|case|assert|filter|check|valid(?:ate)?|verify|auth(?:orize|enticate)?|'
    r'perm(?:ission)?|role|tenant|org|dept|comcode|company|where|and|or|having|limit)\b|'
    r'\b(?:check|valid|verify|filter|auth|assert|guard|ensure|require|audit)[A-Za-z0-9_]*\s*\(|'
    r'机构|部门|权限|校验|过滤|拦截|风控|金额|保费)'
)
_CALL_ORDER_LINE_RE = re.compile(r'(?:\b[A-Za-z_][A-Za-z0-9_]*\s*\()')
_EARLY_EXIT_RE = re.compile(r'\b(return|continue|break)\b([^;{}]*)')
_REJECT_RETURN_RE = re.compile(r'^\s*(?:false|False|null|None)\s*;?\s*$')
_BRANCH_OPEN_RE = re.compile(r'\b(?:if|else\s+if|else|elif|switch|for|while|try|catch|except)\b')
_BRANCH_START_RE = re.compile(r'^(?:else\s+if|if|else|elif|switch|for|while|try|catch|except|finally|with|match|case)\b')
_BRACE_CASE_LABEL_RE = re.compile(r'^(?:case\b|default\s*:)')
_PY_CANON_PARENS_KW_RE = re.compile(r'^(if|elif|while)\b')
_CONTROL_KW_RE = re.compile(r'^(?:if|else|for|while|switch|catch|synchronized|try|do)\b')
_NON_METHOD_HEADER_KW_RE = re.compile(r'^(?:if|else|for|while|switch|catch|synchronized|try|do|return|throw|new|case|yield|await|class|interface|enum|record|package|import)\b')
_PY_DEF_RE = re.compile(r'^(\s*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(')
_BRACE_FUNC_DECL_RE = re.compile(
    r'^\s*'
    r'(?:(?:public|private|protected|static|final|abstract|synchronized|async|default|override|readonly|export|virtual)\s+)*'
    r'(?:<[\w<>\[\],.?&\s]+>\s+)?'
    r'(?:'
    r'function\s+[A-Za-z_]\w*'
    r'|[A-Za-z_][\w<>\[\],.?&\s]*\s+[A-Za-z_]\w*'
    r'|(?:get\s+|set\s+)?[A-Za-z_]\w*'
    r')\s*'
    r'\([^;]*\)\s*'
    r'(?:throws\s+[\w.,\s]+|:\s*[\w<>\[\],.|?&\s]+)?'
    r'\{\s*$'
)
_STRING_LITERAL_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_END_LINE_COMMENT_RE = re.compile(r'(?://|#|--).*$')
_PUNCT_WS_RE = re.compile(r'\s*([()\[\]{};,=<>!&|+\-*/?:.])\s*')
_MULTI_WS_RE = re.compile(r'\s+')
_SCOPE_MAX_CODE_LINES = 2000
_SCOPE_MAX_PHYSICAL_LINES = 20000


def _is_code_comment_line(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith(('//', '#', '/*', '*', '--', '<!--'))


def _strip_inline_code_noise(line: str, *, is_python: bool = False) -> str:
    """保留引号外结构并剔除字符串字面量与行尾注释（避免误把 Java `i--` 当 SQL 注释）。"""
    out: list[str] = []
    i = 0
    n = len(line)
    quote = ''
    while i < n:
        ch = line[i]
        if quote:
            if ch == '\\' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ''
                out.append('""')
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if is_python and ch == '#':
            break
        if not is_python and ch == '/' and i + 1 < n and line[i + 1] == '/':
            break
        out.append(ch)
        i += 1
    return ''.join(out)


def _normalize_stmt_keep_strings(line: str, *, is_python: bool = False) -> str:
    """规范化代码行空白（保留字符串内容与大小写），使纯格式调整不触发误报。"""
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(line)
    quote = ''

    def _flush_buf() -> None:
        if not buf:
            return
        seg = ''.join(buf)
        buf.clear()
        seg = _MULTI_WS_RE.sub(' ', seg)
        seg = _PUNCT_WS_RE.sub(r'\1', seg)
        if seg:
            parts.append(seg)

    while i < n:
        ch = line[i]
        if quote:
            buf.append(ch)
            if ch == '\\' and i + 1 < n:
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ''
                parts.append(''.join(buf))
                buf.clear()
            i += 1
            continue
        if ch in ('"', "'"):
            _flush_buf()
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if is_python and ch == '#':
            break
        if not is_python and ch == '/' and i + 1 < n and line[i + 1] == '/':
            break
        buf.append(ch)
        i += 1
    _flush_buf()
    return ''.join(parts).strip()


def _strip_leading_annotations(cleaned_line: str) -> str:
    """循环剥离行首注解（如 `@Override`、`@SuppressWarnings({"a"})`），保留后续修饰符与方法头。"""
    s = cleaned_line.lstrip()
    n = len(s)
    pos = 0
    while pos < n and s[pos] == '@':
        pos += 1
        while pos < n and (s[pos].isalnum() or s[pos] in '._$'):
            pos += 1
        while pos < n and s[pos].isspace():
            pos += 1
        if pos < n and s[pos] == '(':
            depth = 0
            while pos < n:
                ch = s[pos]
                if ch == '(':
                    depth += 1
                elif ch == ')':
                    depth -= 1
                    if depth == 0:
                        pos += 1
                        break
                pos += 1
            while pos < n and s[pos].isspace():
                pos += 1
    return s[pos:].strip()


def _strip_inline_annotations_before_params(cleaned_line: str) -> str:
    """剥离方法参数列表 `(` 之前的前缀/返回类型注解（如 `public @Nullable Order`）。"""
    p_idx = cleaned_line.find('(')
    if p_idx < 0:
        return _strip_leading_annotations(cleaned_line)
    # 仅处理参数列表之前的部分，避免破坏参数内注解结构
    head = _strip_leading_annotations(cleaned_line[:p_idx])
    out: list[str] = []
    i = 0
    n = len(head)
    while i < n:
        if head[i] == '@':
            i += 1
            while i < n and (head[i].isalnum() or head[i] in '._$'):
                i += 1
            while i < n and head[i].isspace():
                i += 1
            if i < n and head[i] == '(':
                depth = 0
                while i < n:
                    if head[i] == '(':
                        depth += 1
                    elif head[i] == ')':
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                    i += 1
            out.append(' ')
            continue
        out.append(head[i])
        i += 1
    cleaned_head = _MULTI_WS_RE.sub(' ', ''.join(out)).strip()
    return (cleaned_head + ' ' + cleaned_line[p_idx:]).strip() if cleaned_head else cleaned_line[p_idx:].strip()


def _find_brace_outside_parens(cleaned_line: str, initial_paren_depth: int = 0) -> tuple[int | None, int]:
    """在已剥离字符串和注释的代码行中查找括号深度为 0 处的首个 `{`，避免误切注解数组 `{...}`。"""
    depth = max(0, int(initial_paren_depth))
    for idx, ch in enumerate(cleaned_line):
        if ch == '(':
            depth += 1
        elif ch == ')':
            if depth > 0:
                depth -= 1
        elif ch == '{' and depth == 0:
            return idx, depth
    return None, depth


def _has_top_level_arrow_or_equals(cleaned_line: str) -> bool:
    depth = 0
    n = len(cleaned_line)
    for i, ch in enumerate(cleaned_line):
        if ch == '(':
            depth += 1
        elif ch == ')' and depth > 0:
            depth -= 1
        elif depth == 0:
            if ch == '=':
                return True
            if ch == '-' and i + 1 < n and cleaned_line[i + 1] == '>':
                return True
    return False


def _is_brace_func_decl(cleaned_line: str) -> bool:
    b_idx, _pd = _find_brace_outside_parens(cleaned_line, 0)
    target = cleaned_line[:b_idx + 1] if b_idx is not None else cleaned_line
    s = _strip_inline_annotations_before_params(target)
    if not s or _CONTROL_KW_RE.match(s) or _NON_METHOD_HEADER_KW_RE.match(s):
        return False
    if ';' in s[:s.find('(')] if '(' in s else ';' in s:
        return False
    if _has_top_level_arrow_or_equals(s):
        return False
    return bool(_BRACE_FUNC_DECL_RE.match(s))


def _line_brace_delta(cleaned_line: str) -> int:
    return cleaned_line.count('{') - cleaned_line.count('}')


def _py_bracket_delta(cleaned_line: str) -> int:
    return (
        (cleaned_line.count('(') + cleaned_line.count('[') + cleaned_line.count('{'))
        - (cleaned_line.count(')') + cleaned_line.count(']') + cleaned_line.count('}'))
    )


def _split_top_level_colon(line: str, initial_depth: int = 0) -> tuple[str, str] | None:
    """在 Python 括号深度为 0 且引号外查找首个非 `:=` / `::` 冒号，返回 `(header_with_colon, rest)`。"""
    depth = max(0, int(initial_depth))
    n = len(line)
    quote = ''
    idx = 0
    while idx < n:
        ch = line[idx]
        if quote:
            if ch == '\\' and idx + 1 < n:
                idx += 2
                continue
            if ch == quote:
                quote = ''
            idx += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            idx += 1
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}' and depth > 0:
            depth -= 1
        elif ch == ':' and depth == 0:
            if idx + 1 < n and line[idx + 1] in ('=', ':'):
                idx += 1
                continue
            if idx > 0 and line[idx - 1] == ':':
                idx += 1
                continue
            return line[:idx + 1].strip(), line[idx + 1:].strip()
        idx += 1
    return None


def _remaining_enclosing_scope_lines(
    pre_text: str,
    insert_pre_idx: int,
    *,
    is_python: bool,
    max_scan_lines: int | None = None,
    max_code_lines: int = _SCOPE_MAX_CODE_LINES,
    max_physical_lines: int = _SCOPE_MAX_PHYSICAL_LINES,
) -> tuple[list[str], bool]:
    """扫描目标文件中新增行之后、同一方法/函数作用域内的剩余代码行。

    统一复用方法区间解析器，返回 `(lines, truncated)`：明确区分「已扫到方法结尾 / 不在方法体内」与「达到上限或结构未闭合」。
    """
    pre_lines = pre_text.splitlines()
    start_idx = max(0, int(insert_pre_idx))
    if start_idx >= len(pre_lines):
        return [], False
    phys_limit = max_scan_lines if max_scan_lines is not None else max_physical_lines
    code_limit = max_scan_lines if max_scan_lines is not None else max_code_lines
    out: list[str] = []

    if is_python:
        py_methods, py_trunc = _extract_python_methods_with_body(pre_text)
        if py_trunc:
            return [], True
        enclosing_py: tuple[int, int] | None = None
        for _sig, _occ, def_op, end_cl, body_op in py_methods:
            if body_op <= start_idx <= end_cl and def_op < start_idx:
                if enclosing_py is None or (end_cl - def_op) < (enclosing_py[1] - enclosing_py[0]):
                    enclosing_py = (def_op, end_cl)
        if enclosing_py is None:
            return [], False
        idx = start_idx
        phys_seen = 0
        stop_idx = min(len(pre_lines), enclosing_py[1] + 1)
        while idx < stop_idx:
            if phys_seen >= phys_limit or len(out) >= code_limit:
                return out, True
            ln = pre_lines[idx]
            idx += 1
            phys_seen += 1
            if _is_code_comment_line(ln):
                continue
            out.append(ln)
        return out, False

    brace_methods, brace_trunc = _extract_brace_methods_with_body(pre_text)
    if brace_trunc:
        return [], True
    enclosing_brace: tuple[int, int, int] | None = None
    for _sig, _occ, span_op, close_cl, body_op in brace_methods:
        if body_op < start_idx <= close_cl:
            if enclosing_brace is None or (close_cl - span_op) < (enclosing_brace[1] - enclosing_brace[0]):
                enclosing_brace = (span_op, close_cl, body_op)
    if enclosing_brace is None:
        # 仅在文件顶层或类体顶层（depth <= 1，如新增类辅助方法）直接返回空；
        # 若位于未识别方法签名的嵌套代码块内（depth >= 2），回退扫至当前块闭合，防保护退化。
        cur_depth = 0
        in_bc = False
        for pre_ln in pre_lines[:start_idx]:
            ps = pre_ln.strip()
            if in_bc:
                if '*/' in ps:
                    in_bc = False
                continue
            if ps.startswith('/*'):
                if '*/' not in ps:
                    in_bc = True
                continue
            if _is_code_comment_line(pre_ln):
                continue
            cur_depth += _line_brace_delta(_strip_inline_code_noise(pre_ln, is_python=False))
        if cur_depth <= 1:
            return [], False
        stop_depth = cur_depth
        idx = start_idx
        phys_seen = 0
        while idx < len(pre_lines):
            if phys_seen >= phys_limit or len(out) >= code_limit:
                return out, True
            ln = pre_lines[idx]
            idx += 1
            phys_seen += 1
            s = ln.strip()
            if in_bc:
                if '*/' in s:
                    in_bc = False
                continue
            if s.startswith('/*'):
                if '*/' not in s:
                    in_bc = True
                continue
            if _is_code_comment_line(ln):
                continue
            cleaned = _strip_inline_code_noise(ln, is_python=False)
            delta = _line_brace_delta(cleaned)
            if cur_depth + delta < stop_depth:
                prefix = cleaned.rsplit('}', 1)[0].strip() if '}' in cleaned else cleaned.strip()
                if prefix:
                    out.append(prefix)
                return out, False
            out.append(ln)
            cur_depth += delta
        return out, False
    _span_op, close_cl, _body_op = enclosing_brace
    in_block_comment = False
    idx = start_idx
    phys_seen = 0
    stop_idx = min(len(pre_lines), close_cl + 1)
    while idx < stop_idx:
        if phys_seen >= phys_limit or len(out) >= code_limit:
            return out, True
        ln = pre_lines[idx]
        cur_idx = idx
        idx += 1
        phys_seen += 1
        s = ln.strip()
        if in_block_comment:
            if '*/' in s:
                in_block_comment = False
            continue
        if s.startswith('/*'):
            if '*/' not in s:
                in_block_comment = True
            continue
        if _is_code_comment_line(ln):
            continue
        if cur_idx == close_cl:
            cleaned = _strip_inline_code_noise(ln, is_python=False)
            prefix = cleaned.rsplit('}', 1)[0].strip() if '}' in cleaned else cleaned.strip()
            if prefix:
                out.append(prefix)
            return out, False
        out.append(ln)
    return out, False


def _detect_added_branch_wrap(raw_lines: tuple[str, ...], *, is_python: bool) -> str | None:
    """检测纯新增分支条件（含 Python 多行 `if (...) :` / `\\` 续行与 Java `if (...) {`）包裹既有未改上下文代码行。"""
    added_branch_depth = 0
    pending_branch = False
    pending_py_indent: int | None = None
    py_hdr_indent: int | None = None
    py_hdr_depth = 0
    py_hdr_cont = False
    for raw in raw_lines:
        if not raw:
            continue
        tag = raw[0]
        body = raw[1:]
        if _is_code_comment_line(body):
            continue
        cleaned = _strip_inline_code_noise(body, is_python=is_python)
        stripped = cleaned.strip()
        if tag == '+':
            if is_python:
                indent = len(body) - len(body.lstrip(' \t'))
                if py_hdr_indent is not None:
                    py_hdr_depth += _py_bracket_delta(cleaned)
                    py_hdr_cont = stripped.endswith('\\')
                    if py_hdr_depth <= 0 and not py_hdr_cont and stripped.endswith(':'):
                        pending_py_indent = py_hdr_indent
                        py_hdr_indent = None
                        py_hdr_depth = 0
                        py_hdr_cont = False
                    continue
                if _BRANCH_OPEN_RE.match(stripped):
                    b_depth = _py_bracket_delta(cleaned)
                    b_cont = stripped.endswith('\\')
                    if b_depth <= 0 and not b_cont and stripped.endswith(':'):
                        pending_py_indent = indent
                    elif b_depth > 0 or b_cont:
                        py_hdr_indent = indent
                        py_hdr_depth = b_depth
                        py_hdr_cont = b_cont
                elif pending_py_indent is not None and indent <= pending_py_indent:
                    pending_py_indent = None
            else:
                opens_branch = bool(_BRANCH_OPEN_RE.search(stripped))
                if opens_branch:
                    pending_branch = True
                delta = _line_brace_delta(cleaned)
                if pending_branch and '{' in cleaned:
                    if delta > 0:
                        added_branch_depth += delta
                    pending_branch = False
                elif delta > 0 and added_branch_depth > 0:
                    added_branch_depth += delta
                elif delta < 0:
                    added_branch_depth = max(0, added_branch_depth + delta)
                    if added_branch_depth == 0:
                        pending_branch = False
                elif pending_branch and stripped.endswith(';'):
                    pending_branch = False
        elif tag == ' ':
            if is_python:
                if py_hdr_indent is not None:
                    return body.strip()[:90]
                if pending_py_indent is not None:
                    indent = len(body) - len(body.lstrip(' \t'))
                    if indent > pending_py_indent:
                        return body.strip()[:90]
                    pending_py_indent = None
            else:
                if stripped in ('}', ');', '};'):
                    continue
                if added_branch_depth > 0 or pending_branch:
                    return body.strip()[:90]
    return None


def _detect_early_exit_bypass(
    hunk,
    *,
    pre_context: tuple[str | None, int | None, int] | None,
) -> tuple[str, str, str] | None:
    """检测纯新增提前返回/跳过（return/continue/break）是否绕过目标原有逻辑或校验。

    兼容跳过纯新增的多行 Java（含参数注解、独立 `{`）与多行 Python 辅助函数内部 `return`。
    返回 `(issue_code, message, detail)` 或 `None`。
    """
    if hunk.old_start == 0 and hunk.old_count == 0:
        return None
    is_python = hunk.relative_path.lower().endswith('.py')
    pre_text, match_line, _pre_line_count = pre_context if pre_context is not None else (None, None, 0)
    new_func_depth = 0
    new_hdr_parts: list[str] = []
    new_hdr_paren_depth = 0
    new_py_def_indent: int | None = None
    new_py_in_hdr = False
    new_py_hdr_depth = 0
    new_py_hdr_cont = False
    pre_seen_before = 0

    for idx, raw in enumerate(hunk.raw_lines):
        if not raw:
            continue
        if raw[0] in (' ', '-'):
            pre_seen_before += 1
            continue
        if raw[0] != '+':
            continue
        body = raw[1:]
        if _is_code_comment_line(body):
            continue
        cleaned = _strip_inline_code_noise(body, is_python=is_python)
        stripped = cleaned.strip()
        if is_python:
            indent = len(body) - len(body.lstrip(' \t'))
            if new_py_in_hdr:
                prev_depth = new_py_hdr_depth
                new_py_hdr_depth += _py_bracket_delta(cleaned)
                new_py_hdr_cont = stripped.endswith('\\')
                if new_py_hdr_depth <= 0 and not new_py_hdr_cont and _split_top_level_colon(stripped, initial_depth=prev_depth) is not None:
                    new_py_in_hdr = False
                    new_py_hdr_depth = 0
                    new_py_hdr_cont = False
                continue
            m_def = _PY_DEF_RE.match(body)
            if m_def:
                new_py_def_indent = len(m_def.group(1))
                d_delta = _py_bracket_delta(cleaned)
                d_cont = stripped.endswith('\\')
                if d_delta > 0 or d_cont or _split_top_level_colon(stripped, initial_depth=0) is None:
                    new_py_in_hdr = True
                    new_py_hdr_depth = d_delta
                    new_py_hdr_cont = d_cont
                continue
            if new_py_def_indent is not None:
                if indent > new_py_def_indent:
                    continue
                new_py_def_indent = None
        else:
            delta = _line_brace_delta(cleaned)
            if new_func_depth > 0:
                new_func_depth = max(0, new_func_depth + delta)
                continue
            if new_hdr_parts:
                b_idx, next_paren_depth = _find_brace_outside_parens(stripped, new_hdr_paren_depth)
                if ';' in stripped and (b_idx is None or stripped.index(';') < b_idx):
                    new_hdr_parts.clear()
                    new_hdr_paren_depth = 0
                elif b_idx is not None:
                    before_brace = stripped[:b_idx]
                    after_brace = stripped[b_idx:]
                    body_delta = _line_brace_delta(after_brace)
                    joined_decl = ' '.join([*new_hdr_parts, before_brace]).strip() + ' {'
                    new_hdr_parts.clear()
                    new_hdr_paren_depth = 0
                    if _is_brace_func_decl(joined_decl):
                        if body_delta > 0:
                            new_func_depth = body_delta
                        continue
                elif ('}' in stripped or stripped.startswith('@')) and new_hdr_paren_depth <= 0 and next_paren_depth <= 0:
                    new_hdr_parts.clear()
                    new_hdr_paren_depth = 0
                else:
                    new_hdr_parts.append(stripped)
                    new_hdr_paren_depth += stripped.count('(') - stripped.count(')')
                    if new_hdr_paren_depth < 0 or len(new_hdr_parts) > 40:
                        new_hdr_parts.clear()
                        new_hdr_paren_depth = 0
                    continue
            b_idx_single, _pd_s = _find_brace_outside_parens(stripped, 0)
            if b_idx_single is not None and _is_brace_func_decl(stripped[:b_idx_single + 1]):
                body_delta = _line_brace_delta(stripped[b_idx_single:])
                if body_delta > 0:
                    new_func_depth = body_delta
                continue
            no_ann = _strip_leading_annotations(stripped)
            if (
                no_ann
                and '{' not in stripped
                and '}' not in stripped
                and ';' not in stripped
                and not _NON_METHOD_HEADER_KW_RE.match(no_ann)
                and '(' in no_ann
                and not _has_top_level_equals(no_ann)
            ):
                new_hdr_parts = [stripped]
                new_hdr_paren_depth = stripped.count('(') - stripped.count(')')
                continue

        exits = list(_EARLY_EXIT_RE.finditer(cleaned))
        if not exits:
            continue
        truncated = False
        if pre_text is not None and match_line is not None:
            insert_pre_idx = (int(match_line) - 1) + pre_seen_before
            scanned_lines, truncated = _remaining_enclosing_scope_lines(
                pre_text,
                insert_pre_idx,
                is_python=is_python,
            )
            remaining = [
                ln for ln in scanned_lines
                if ln.strip() not in ('', '}', ');', '};')
            ]
        else:
            remaining = [
                ln[1:] for ln in hunk.raw_lines[idx + 1:]
                if ln.startswith(' ') and not _is_code_comment_line(ln[1:])
                and ln[1:].strip() not in ('', '}', ');', '};')
            ]
        has_remaining_code = bool(remaining)
        has_remaining_guard = any(
            _LOGIC_PROTECTED_TARGET_RE.search(_strip_inline_code_noise(ln, is_python=is_python))
            for ln in remaining
        )
        for m_exit in exits:
            kw = m_exit.group(1)
            expr = m_exit.group(2).strip()
            is_reject_return = (kw == 'return' and bool(_REJECT_RETURN_RE.match(expr)))
            if not is_reject_return:
                if has_remaining_code:
                    sample_next = remaining[0].strip()[:60]
                    return (
                        'LOGIC_EARLY_EXIT_BYPASS',
                        f'r{hunk.revision} `{hunk.relative_path}` 新增提前退出（`{body.strip()[:70]}`），'
                        f'可能绕过其后现有逻辑（如 `{sample_next}`），已暂停交人工确认。',
                        f'{hunk.hunk_id} | +{body.strip()[:90]}',
                    )
                if truncated:
                    return (
                        'LOGIC_SCOPE_SCAN_INCOMPLETE',
                        f'r{hunk.revision} `{hunk.relative_path}` 新增提前退出（`{body.strip()[:70]}`），'
                        '后续作用域达到扫描上限，无法确认是否存在原有校验或逻辑，已暂停交人工核实。',
                        f'{hunk.hunk_id} | +{body.strip()[:90]}',
                    )
                if pre_text is None:
                    return (
                        'LOGIC_EARLY_EXIT_BYPASS',
                        f'r{hunk.revision} `{hunk.relative_path}` 新增提前退出（`{body.strip()[:70]}`），'
                        '无法完整核实后续目标逻辑，已暂停交人工核实。',
                        f'{hunk.hunk_id} | +{body.strip()[:90]}',
                    )
            elif has_remaining_guard:
                guard_sample = next(
                    (ln.strip()[:60] for ln in remaining if _LOGIC_PROTECTED_TARGET_RE.search(_strip_inline_code_noise(ln, is_python=is_python))),
                    '',
                )
                return (
                    'LOGIC_EARLY_EXIT_BYPASS',
                    f'r{hunk.revision} `{hunk.relative_path}` 在原有条件/校验前新增提前返回（`{body.strip()[:70]}`），'
                    f'可能改变或绕过 `{guard_sample}`，已暂停交人工确认。',
                    f'{hunk.hunk_id} | +{body.strip()[:90]}',
                )
            elif truncated:
                return (
                    'LOGIC_SCOPE_SCAN_INCOMPLETE',
                    f'r{hunk.revision} `{hunk.relative_path}` 新增提前返回（`{body.strip()[:70]}`），'
                    '后续作用域达到扫描上限，无法确认是否绕过原有条件或校验，已暂停交人工核实。',
                    f'{hunk.hunk_id} | +{body.strip()[:90]}',
                )
    return None


_PURE_LOG_HEADER_RE = re.compile(r'^(?:log|logger|LOGGER)\.(?:trace|debug|info|warn)\s*\(')
_PURE_LOG_FORBIDDEN_KW_RE = re.compile(r'\bnew\s+')


def _is_pure_log_stmt(stmt: str) -> bool:
    """窄豁免判定：仅允许独立、无嵌套调用、无 f-string/lambda/new/链式调用的纯日志输出语句。

    - 接收者必须精确为 `log` / `logger` / `LOGGER`（排除 `audit.log` 等链式属性）；
    - 方法名必须精确为 `trace` / `debug` / `info` / `warn`（不含 `error`）；
    - 引号感知扫描括号内参数：若存在任意嵌套方法调用（如 `logger.info("x={}", saveOrder(req))`）、
      Python f-string（`f"..."`）、`->`/`=>`/`new`/`;` 或闭合括号后接其他调用/语句，一律返回 False 继续拦截。
    """
    s = str(stmt or '').strip()
    if not s:
        return False
    m = _PURE_LOG_HEADER_RE.match(s)
    if not m:
        return False
    open_idx = m.end() - 1
    n = len(s)
    depth = 1
    quote = ''
    i = open_idx + 1
    prev_sig = '('
    unquoted_buf: list[str] = []
    while i < n and depth > 0:
        ch = s[i]
        if quote:
            if ch == '\\' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ''
            i += 1
            continue
        if ch in ('"', "'"):
            # Python f-string / rf-string / fr-string 引号内可能含任意表达式调用，保守拒绝豁免
            j = i - 1
            while j >= 0 and (s[j].isalnum() or s[j] == '_'):
                j -= 1
            prefix = s[j + 1:i]
            if prefix and all(c in 'fFrRbBuU' for c in prefix) and ('f' in prefix or 'F' in prefix):
                return False
            quote = ch
            prev_sig = 'S'
            unquoted_buf.append(' ')
            i += 1
            continue
        if ch == ':' and i + 1 < n and s[i + 1] == '=':
            return False
        if ch == '(':
            if prev_sig and (prev_sig.isalnum() or prev_sig in ('_', ')', ']')):
                return False
            depth += 1
            prev_sig = '('
            unquoted_buf.append(ch)
            i += 1
            continue
        if ch == ')':
            depth -= 1
            prev_sig = ')'
            if depth > 0:
                unquoted_buf.append(ch)
            i += 1
            continue
        if ch == ';':
            return False
        if ch == '-' and i + 1 < n and s[i + 1] == '>':
            return False
        if ch == '=' and i + 1 < n and s[i + 1] == '>':
            return False
        if not ch.isspace():
            prev_sig = ch
        unquoted_buf.append(ch)
        i += 1
    if quote or depth != 0:
        return False
    if _PURE_LOG_FORBIDDEN_KW_RE.search(''.join(unquoted_buf)):
        return False
    tail = s[i:].strip()
    return tail in ('', ';')


def _compute_full_target_sha256(target_wc_path: str, rel_path: str, pre_text: str | None) -> str:
    """计算目标文件完整 64 位 SHA-256（优先读取磁盘实时字节，独立无工作副本调用时回退到 pre_text）。"""
    wc = str(target_wc_path or '').strip()
    if wc:
        wc_abs = os.path.abspath(wc)
        norm_rel = str(rel_path or '').replace('\\', '/').lstrip('/')
        abs_p = os.path.normpath(os.path.join(wc_abs, norm_rel))
        try:
            if os.path.commonpath([wc_abs, os.path.abspath(abs_p)]) == wc_abs and os.path.isfile(abs_p):
                h = hashlib.sha256()
                with open(abs_p, 'rb') as stream:
                    for chunk in iter(lambda: stream.read(65536), b''):
                        h.update(chunk)
                return h.hexdigest()
        except (ValueError, OSError):
            pass
    if pre_text is not None:
        return hashlib.sha256(pre_text.encode('utf-8', errors='surrogateescape')).hexdigest()
    return 'MISSING'


def _bind_logic_risk_issue(
    issue: ValidationIssue,
    *,
    hunk,
    revision: int,
    rel_path: str,
    target_wc_path: str,
    repo_uuid: str,
    pre_text: str | None,
) -> ValidationIssue:
    """为可确认 LOGIC_* 风险绑定无明文哈希键；LOGIC_SCOPE_SCAN_INCOMPLETE 强制不可勾选。"""
    if issue.code in NON_CONFIRMABLE_LOGIC_RISK_CODES:
        msg = issue.message
        if 'IDEA' not in msg and 'TortoiseSVN' not in msg:
            msg = f'{msg}（不可勾选放行，请转 IDEA 或 TortoiseSVN 人工合并）'
        return replace(issue, message=msg, confirmable=False, confirmation_id='')
    if issue.code not in CONFIRMABLE_LOGIC_RISK_CODES or hunk is None:
        return issue
    target_sha = _compute_full_target_sha256(target_wc_path, rel_path, pre_text)
    source_fp = compute_hunk_fingerprint(
        repo_uuid=repo_uuid,
        revision=revision,
        relative_path=rel_path,
        raw_lines=hunk.raw_lines,
        old_no_newline=bool(getattr(hunk, 'old_no_newline', False)),
        new_no_newline=bool(getattr(hunk, 'new_no_newline', False)),
    )
    cid = compute_logic_risk_confirmation_id(
        hunk_id=hunk.hunk_id,
        issue_code=issue.code,
        target_snapshot_sha256=target_sha,
        source_diff_fingerprint=source_fp,
    )
    return replace(
        issue,
        confirmable=True,
        confirmation_id=cid,
        risk_hunk_id=hunk.hunk_id,
        target_snapshot_sha256=target_sha,
        source_diff_fingerprint=source_fp,
    )


def _is_protected_method_stmt(norm_stmt: str, cleaned_stmt: str) -> bool:
    if not norm_stmt or norm_stmt in ('{', '}', ';'):
        return False
    if _is_pure_log_stmt(norm_stmt):
        return False
    if _LOGIC_GUARD_LINE_RE.search(cleaned_stmt):
        return True
    if _CALL_ORDER_LINE_RE.search(cleaned_stmt) and not _BRANCH_START_RE.match(cleaned_stmt.strip()):
        return True
    return False


def _split_balanced_branch_header(norm_line: str) -> tuple[str, str]:
    """将单行 `if(cond)stmt;` / `if(cond){stmt;}` 拆分为 `(branch_header, trailing_body)`。"""
    s = norm_line.strip()
    m = _BRANCH_START_RE.match(s)
    if not m:
        return '', s
    kw = m.group(0)
    pos = m.end()
    if kw in ('else', 'try', 'finally'):
        return kw, s[pos:].strip()
    if pos < len(s) and s[pos] == '(':
        depth = 0
        quote = ''
        i = pos
        while i < len(s):
            ch = s[i]
            if quote:
                if ch == '\\' and i + 1 < len(s):
                    i += 2
                    continue
                if ch == quote:
                    quote = ''
                i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
            elif ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    return s[:i + 1].strip(), s[i + 1:].strip()
            i += 1
    return '', s


def _extract_brace_methods_with_body(text: str) -> tuple[list[tuple[str, int, int, int, int]], bool]:
    """提取花括号语言的方法区间 `(sig_norm, occ_idx, span_start_line0, close_line0, body_open_line0)`。

    兼容多行参数列表、独立左花括号换行及 `throws` 换行等常见方法声明写法。
    """
    lines = text.splitlines()
    methods: list[tuple[str, int, int, int, int]] = []
    occ_counts: Counter[str] = Counter()
    stack: list[tuple[str, str, int]] = []
    in_block_comment = False
    hdr_parts: list[str] = []
    hdr_start_idx = -1
    hdr_paren_depth = 0

    for idx, ln in enumerate(lines):
        s = ln.strip()
        if in_block_comment:
            if '*/' in s:
                in_block_comment = False
            continue
        if s.startswith('/*'):
            if '*/' not in s:
                in_block_comment = True
            continue
        if _is_code_comment_line(ln):
            continue
        cleaned = _strip_inline_code_noise(ln, is_python=False)
        stripped = cleaned.strip()
        if not stripped:
            continue
        delta = _line_brace_delta(cleaned)

        # 优先续接多行方法声明头（参数换行 / 独立 `{` 行 / `throws` 换行 / 带数组注解同行 `) {`）
        if hdr_parts:
            b_idx, next_paren_depth = _find_brace_outside_parens(stripped, hdr_paren_depth)
            if ';' in stripped and (b_idx is None or stripped.index(';') < b_idx):
                hdr_parts.clear()
                hdr_start_idx = -1
                hdr_paren_depth = 0
            elif b_idx is not None:
                before_brace = stripped[:b_idx]
                after_brace = stripped[b_idx:]
                body_delta = _line_brace_delta(after_brace)
                joined_decl = ' '.join([*hdr_parts, before_brace]).strip() + ' {'
                start_i = hdr_start_idx
                hdr_parts.clear()
                hdr_start_idx = -1
                hdr_paren_depth = 0
                if _is_brace_func_decl(joined_decl):
                    sig = _normalize_stmt_keep_strings(joined_decl.rsplit('{', 1)[0], is_python=False)
                    occ = occ_counts[sig]
                    occ_counts[sig] += 1
                    if body_delta == 0 and '}' in after_brace:
                        methods.append((sig, occ, start_i, idx, idx))
                        continue
                    if body_delta > 0:
                        stack.append(('method', sig, start_i))
                        for _ in range(body_delta - 1):
                            stack.append(('block', '', idx))
                        methods.append((sig, occ, start_i, -1, idx))
                        continue
            elif ('}' in stripped or stripped.startswith('@')) and hdr_paren_depth <= 0 and next_paren_depth <= 0:
                hdr_parts.clear()
                hdr_start_idx = -1
                hdr_paren_depth = 0
            else:
                hdr_parts.append(stripped)
                hdr_paren_depth += stripped.count('(') - stripped.count(')')
                if hdr_paren_depth < 0 or len(hdr_parts) > 40:
                    hdr_parts.clear()
                    hdr_start_idx = -1
                    hdr_paren_depth = 0
                continue

        b_idx_single, _pd_s = _find_brace_outside_parens(stripped, 0)
        if b_idx_single is not None and _is_brace_func_decl(stripped[:b_idx_single + 1]):
            sig = _normalize_stmt_keep_strings(stripped[:b_idx_single], is_python=False)
            body_delta = _line_brace_delta(stripped[b_idx_single:])
            if body_delta == 0 and '}' in stripped[b_idx_single:]:
                occ = occ_counts[sig]
                occ_counts[sig] += 1
                methods.append((sig, occ, idx, idx, idx))
                continue
            if body_delta > 0:
                occ = occ_counts[sig]
                occ_counts[sig] += 1
                stack.append(('method', sig, idx))
                for _ in range(body_delta - 1):
                    stack.append(('block', '', idx))
                methods.append((sig, occ, idx, -1, idx))
                continue

        # 尝试开始缓冲多行方法声明头（仅在当前不在方法体内、无 `;` / `{` / `=` 且非控制语句时）
        no_ann = _strip_leading_annotations(stripped)
        if (
            not any(kind == 'method' for kind, _sig, _op in stack)
            and no_ann
            and '{' not in stripped
            and '}' not in stripped
            and ';' not in stripped
            and not _NON_METHOD_HEADER_KW_RE.match(no_ann)
            and '(' in no_ann
            and not _has_top_level_equals(no_ann)
        ):
            hdr_parts = [stripped]
            hdr_start_idx = idx
            hdr_paren_depth = stripped.count('(') - stripped.count(')')
            continue

        if delta > 0:
            for _ in range(delta):
                stack.append(('block', '', idx))
        elif delta < 0:
            for _ in range(-delta):
                if stack:
                    kind, sig, open_idx = stack.pop()
                    if kind == 'method':
                        for m_i in range(len(methods) - 1, -1, -1):
                            msig, mocc, mopen, mclose, mbody = methods[m_i]
                            if mclose == -1 and mopen == open_idx and msig == sig:
                                methods[m_i] = (msig, mocc, mopen, idx, mbody)
                                break
    truncated = any(mclose == -1 for _s, _o, _op, mclose, _b in methods)
    return methods, truncated


def _has_top_level_equals(cleaned_line: str) -> bool:
    depth = 0
    for ch in cleaned_line:
        if ch == '(':
            depth += 1
        elif ch == ')' and depth > 0:
            depth -= 1
        elif ch == '=' and depth == 0:
            return True
    return False


def _extract_brace_methods(text: str) -> tuple[list[tuple[str, int, int, int]], bool]:
    """提取花括号语言的方法区间 `(sig_norm, occ_idx, open_line0, close_line0)`。"""
    methods_full, truncated = _extract_brace_methods_with_body(text)
    return [(sig, occ, op, cl) for sig, occ, op, cl, _body in methods_full], truncated


def _strip_outer_param_trailing_comma(sig: str) -> str:
    """仅去除函数最外层参数列表的尾随逗号（如 `a:str,)->None:`），保留默认单元素元组 `(1,)`。"""
    depth = 0
    for i, ch in enumerate(sig):
        if ch == '(':
            depth += 1
        elif ch == ')':
            if depth == 1 and i > 0 and sig[i - 1] == ',':
                return sig[:i - 1] + sig[i:]
            if depth > 0:
                depth -= 1
    return sig


def _extract_python_methods_with_body(text: str) -> tuple[list[tuple[str, int, int, int, int]], bool]:
    """提取 Python `def` 函数区间 `(sig_norm, occ_idx, def_line0, end_line0, body_start_line0)`。

    兼容 PEP-8 多行参数签名、类型注解冒号、返回类型注解与续行符 `\\`，未闭合头部返回 `truncated=True`。
    """
    lines = text.splitlines()
    methods: list[tuple[str, int, int, int, int]] = []
    occ_counts: Counter[str] = Counter()
    stack: list[tuple[int, str, int, int, int]] = []
    in_def_hdr = False
    hdr_indent = 0
    hdr_start_idx = -1
    hdr_parts: list[str] = []
    hdr_depth = 0
    hdr_cont = False

    for idx, ln in enumerate(lines):
        if _is_code_comment_line(ln):
            continue
        cleaned = _strip_inline_code_noise(ln, is_python=True).strip()
        if not cleaned:
            continue
        indent = len(ln) - len(ln.lstrip(' \t'))

        if in_def_hdr:
            prev_depth = hdr_depth
            hdr_parts.append(cleaned)
            hdr_depth += _py_bracket_delta(cleaned)
            hdr_cont = cleaned.endswith('\\')
            if hdr_depth <= 0 and not hdr_cont:
                split_hdr = _split_top_level_colon(cleaned, initial_depth=prev_depth)
                if split_hdr is not None:
                    raw_sig_parts = [*hdr_parts[:-1], split_hdr[0]]
                    sig = _strip_outer_param_trailing_comma(
                        _normalize_stmt_keep_strings(' '.join(raw_sig_parts), is_python=True)
                    )
                    occ = occ_counts[sig]
                    occ_counts[sig] += 1
                    body_start = idx if split_hdr[1] else idx + 1
                    stack.append((hdr_indent, sig, occ, hdr_start_idx, body_start))
                    in_def_hdr = False
                    hdr_parts.clear()
                    hdr_depth = 0
                    hdr_cont = False
            continue

        while stack and indent <= stack[-1][0]:
            _d_ind, sig, occ, def_idx, body_start = stack.pop()
            methods.append((sig, occ, def_idx, idx - 1, body_start))

        m_def = _PY_DEF_RE.match(ln)
        if m_def:
            d_ind = len(m_def.group(1))
            d_depth = _py_bracket_delta(cleaned)
            d_cont = cleaned.endswith('\\')
            split_hdr = _split_top_level_colon(cleaned) if (d_depth <= 0 and not d_cont) else None
            if split_hdr is not None:
                sig = _strip_outer_param_trailing_comma(
                    _normalize_stmt_keep_strings(split_hdr[0], is_python=True)
                )
                occ = occ_counts[sig]
                occ_counts[sig] += 1
                body_start = idx if split_hdr[1] else idx + 1
                stack.append((d_ind, sig, occ, idx, body_start))
            else:
                in_def_hdr = True
                hdr_indent = d_ind
                hdr_start_idx = idx
                hdr_parts = [cleaned]
                hdr_depth = d_depth
                hdr_cont = d_cont

    last_idx = max(0, len(lines) - 1)
    while stack:
        _d_ind, sig, occ, def_idx, body_start = stack.pop()
        methods.append((sig, occ, def_idx, last_idx, body_start))
    methods.sort(key=lambda item: (item[2], item[3]))
    return methods, in_def_hdr


def _extract_python_methods(text: str) -> list[tuple[str, int, int, int]]:
    """提取 Python `def` 函数区间 `(sig_norm, occ_idx, def_line0, end_line0)`。"""
    methods_full, _trunc = _extract_python_methods_with_body(text)
    return [(sig, occ, op, cl) for sig, occ, op, cl, _body_start in methods_full]


def _canonical_py_branch_header(hdr_norm: str) -> str:
    """将 Python `if(org_code!="01"):` 统一规整为 `if org_code!="01":`（保留 `if(a)and(b):`）。"""
    s = hdr_norm.strip()
    if not s.endswith(':'):
        return s
    m = _PY_CANON_PARENS_KW_RE.match(s)
    if not m:
        return s
    kw = m.group(1)
    rest = s[m.end():-1].strip()
    if len(rest) >= 2 and rest[0] == '(' and rest[-1] == ')':
        depth = 0
        quote = ''
        i = 0
        n = len(rest)
        while i < n:
            ch = rest[i]
            if quote:
                if ch == '\\' and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = ''
                i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                i += 1
                continue
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    if i == n - 1:
                        return f'{kw} {rest[1:-1].strip()}:'
                    return s
            i += 1
    return s


def _parse_brace_body_trace(lines: list[str], open_line0: int, close_line0: int) -> tuple[list[tuple[str, tuple[str, ...], str]], bool]:
    """在花括号方法体内提取受保护语句序列 `(norm_stmt, cond_stack, raw_line)`，兼容多行分支条件。"""
    trace: list[tuple[str, tuple[str, ...], str]] = []
    frame_stack: list[str | None] = []
    pending_branch: str | None = None
    in_block_comment = False
    cond_buf: list[str] = []
    cond_paren_depth = 0
    cond_raw_start = ''

    for idx in range(open_line0, min(close_line0 + 1, len(lines))):
        raw_ln = lines[idx]
        s = raw_ln.strip()
        if in_block_comment:
            if '*/' in s:
                in_block_comment = False
            continue
        if s.startswith('/*'):
            if '*/' not in s:
                in_block_comment = True
            continue
        if _is_code_comment_line(raw_ln):
            continue
        cleaned = _strip_inline_code_noise(raw_ln, is_python=False)
        norm = _normalize_stmt_keep_strings(raw_ln, is_python=False)
        if not norm:
            continue
        # 跳过方法声明行本身；若为单行/同行方法 `void f(@SuppressWarnings({"a"}) String tag){stmt;}` 则精确从括号外 `{` 提取内部语句
        if idx == open_line0:
            b_idx, _pd = _find_brace_outside_parens(cleaned, 0)
            if b_idx is None:
                continue
            tail_clean = cleaned[b_idx + 1:].strip()
            tail_norm = _normalize_stmt_keep_strings(tail_clean, is_python=False)
            if close_line0 == open_line0 and tail_norm.endswith('}'):
                tail_norm = tail_norm[:-1].strip()
                tail_clean = tail_clean.rsplit('}', 1)[0].strip()
            if not tail_norm:
                continue
            norm = tail_norm
            cleaned = tail_clean
        elif idx == close_line0 and norm.endswith('}'):
            norm = norm[:-1].strip()
            cleaned = cleaned.rsplit('}', 1)[0].strip()
            if not norm:
                continue

        # 续接多行分支条件（例如 `if (req != null &&\n    req.length() > 0) {`）
        if cond_buf:
            cond_buf.append(norm)
            cond_paren_depth += cleaned.count('(') - cleaned.count(')')
            if cond_paren_depth > 0:
                continue
            norm = ''.join(cond_buf)
            cleaned = _strip_inline_code_noise(norm, is_python=False)
            raw_ln_disp = cond_raw_start or raw_ln.strip()
            cond_buf.clear()
            cond_paren_depth = 0
            cond_raw_start = ''
        else:
            raw_ln_disp = raw_ln.strip()

        # 逐个处理前导 `}`（如 `} else {`）
        while norm.startswith('}'):
            if frame_stack:
                frame_stack.pop()
            norm = norm[1:].strip()
            if cleaned.lstrip().startswith('}'):
                cleaned = cleaned.lstrip()[1:].strip()
            pending_branch = None
        if not norm:
            continue

        cur_conds = tuple(c for c in frame_stack if c)
        if _BRACE_CASE_LABEL_RE.match(norm):
            split_lbl = _split_top_level_colon(norm, initial_depth=0)
            if split_lbl is not None:
                lbl_hdr, lbl_rest = split_lbl
                trace.append((f'@branch:{lbl_hdr}', cur_conds, raw_ln_disp))
                if lbl_rest:
                    rest_clean = _strip_inline_code_noise(lbl_rest, is_python=False)
                    if _is_protected_method_stmt(lbl_rest, rest_clean):
                        trace.append((lbl_rest, cur_conds + (lbl_hdr,), raw_ln_disp))
                continue
        br_hdr, br_rest = _split_balanced_branch_header(norm)
        if not br_hdr and _BRANCH_START_RE.match(norm):
            p_delta = cleaned.count('(') - cleaned.count(')')
            if p_delta > 0:
                cond_buf = [norm]
                cond_paren_depth = p_delta
                cond_raw_start = raw_ln_disp
                continue
        if br_hdr:
            trace.append((f'@branch:{br_hdr}', cur_conds, raw_ln_disp))
            if br_rest.startswith('{'):
                frame_stack.append(br_hdr)
                inner = br_rest[1:].strip()
                closes_here = False
                if inner.endswith('}'):
                    inner = inner[:-1].strip()
                    closes_here = True
                if inner:
                    inner_conds = cur_conds + (br_hdr,)
                    inner_clean = _strip_inline_code_noise(inner, is_python=False)
                    if _is_protected_method_stmt(inner, inner_clean):
                        trace.append((inner, inner_conds, raw_ln_disp))
                if closes_here and frame_stack:
                    frame_stack.pop()
                pending_branch = None
                continue
            if br_rest:
                inner_conds = cur_conds + (br_hdr,)
                inner_clean = _strip_inline_code_noise(br_rest, is_python=False)
                if _is_protected_method_stmt(br_rest, inner_clean):
                    trace.append((br_rest, inner_conds, raw_ln_disp))
                pending_branch = None
                continue
            pending_branch = br_hdr
            continue

        if norm == '{':
            frame_stack.append(pending_branch)
            pending_branch = None
            continue

        trailing_closes = 0
        body_norm = norm
        body_clean = cleaned
        while body_norm.endswith('}'):
            trailing_closes += 1
            body_norm = body_norm[:-1].strip()
            body_clean = body_clean.rstrip()
            if body_clean.endswith('}'):
                body_clean = body_clean[:-1].strip()
        eff_conds = cur_conds + ((pending_branch,) if pending_branch else ())
        if body_norm and _is_protected_method_stmt(body_norm, body_clean):
            trace.append((body_norm, eff_conds, raw_ln_disp))
        pending_branch = None
        for _ in range(trailing_closes):
            if frame_stack:
                frame_stack.pop()
    return trace, bool(cond_buf)


def _parse_python_body_trace(
    lines: list[str],
    def_line0: int,
    end_line0: int,
    *,
    body_start_line0: int | None = None,
) -> tuple[list[tuple[str, tuple[str, ...], str]], bool]:
    """在 Python 函数体内提取受保护语句序列 `(norm_stmt, cond_stack, raw_line)`，兼容多行 `def` 头与多行分支条件。"""
    trace: list[tuple[str, tuple[str, ...], str]] = []
    cond_stack: list[tuple[int, str]] = []
    start_line = def_line0 if body_start_line0 is None else body_start_line0
    header_done = (body_start_line0 is not None and body_start_line0 > def_line0)
    hdr_depth = 0
    hdr_cont = False
    branch_indent: int | None = None
    branch_parts: list[str] = []
    branch_depth = 0
    branch_cont = False
    branch_raw = ''

    for idx in range(start_line, min(end_line0 + 1, len(lines))):
        raw_ln = lines[idx]
        if _is_code_comment_line(raw_ln):
            continue
        cleaned = _strip_inline_code_noise(raw_ln, is_python=True).strip()
        if not cleaned:
            continue
        norm = _normalize_stmt_keep_strings(raw_ln, is_python=True)
        if not header_done:
            prev_hdr_depth = hdr_depth
            hdr_depth += _py_bracket_delta(cleaned)
            hdr_cont = cleaned.endswith('\\')
            if hdr_depth <= 0 and not hdr_cont:
                split_hdr = _split_top_level_colon(cleaned, initial_depth=prev_hdr_depth)
                if split_hdr is not None:
                    header_done = True
                    if not split_hdr[1]:
                        continue
                    cleaned = split_hdr[1]
                    norm = _normalize_stmt_keep_strings(cleaned, is_python=True)
                else:
                    continue
            else:
                continue

        indent = len(raw_ln) - len(raw_ln.lstrip(' \t'))
        if branch_indent is not None:
            prev_br_depth = branch_depth
            branch_parts.append(norm.rstrip('\\'))
            branch_depth += _py_bracket_delta(cleaned)
            branch_cont = cleaned.endswith('\\')
            if branch_depth <= 0 and not branch_cont:
                split_br = _split_top_level_colon(norm, initial_depth=prev_br_depth)
                if split_br is not None:
                    full_hdr = _canonical_py_branch_header(
                        ''.join(branch_parts[:-1]) + _normalize_stmt_keep_strings(split_br[0], is_python=True)
                    )
                    while cond_stack and branch_indent <= cond_stack[-1][0]:
                        cond_stack.pop()
                    outer_conds = tuple(c for _i, c in cond_stack)
                    trace.append((f'@branch:{full_hdr}', outer_conds, branch_raw or raw_ln.strip()))
                    cond_stack.append((branch_indent, full_hdr))
                    if split_br[1]:
                        cur_conds = tuple(c for _i, c in cond_stack)
                        rest_norm = _normalize_stmt_keep_strings(split_br[1], is_python=True)
                        rest_clean = _strip_inline_code_noise(split_br[1], is_python=True).strip()
                        if _is_protected_method_stmt(rest_norm, rest_clean):
                            trace.append((rest_norm, cur_conds, branch_raw or raw_ln.strip()))
                    branch_indent = None
                    branch_parts.clear()
                    branch_depth = 0
                    branch_cont = False
                    branch_raw = ''
            continue

        while cond_stack and indent <= cond_stack[-1][0]:
            cond_stack.pop()
        if not norm:
            continue
        if _BRANCH_START_RE.match(cleaned):
            b_depth = _py_bracket_delta(cleaned)
            b_cont = cleaned.endswith('\\')
            split_br = _split_top_level_colon(norm, initial_depth=0) if (b_depth <= 0 and not b_cont) else None
            if split_br is not None:
                hdr_norm = _canonical_py_branch_header(
                    _normalize_stmt_keep_strings(split_br[0], is_python=True)
                )
                outer_conds = tuple(c for _i, c in cond_stack)
                trace.append((f'@branch:{hdr_norm}', outer_conds, raw_ln.strip()))
                cond_stack.append((indent, hdr_norm))
                if split_br[1]:
                    cur_conds = tuple(c for _i, c in cond_stack)
                    rest_norm = _normalize_stmt_keep_strings(split_br[1], is_python=True)
                    rest_clean = _strip_inline_code_noise(split_br[1], is_python=True).strip()
                    if _is_protected_method_stmt(rest_norm, rest_clean):
                        trace.append((rest_norm, cur_conds, raw_ln.strip()))
                    cond_stack.pop()
                continue
            if b_depth > 0 or b_cont:
                branch_indent = indent
                branch_parts = [norm.rstrip('\\')]
                branch_depth = b_depth
                branch_cont = b_cont
                branch_raw = raw_ln.strip()
                continue
        cur_conds = tuple(c for _i, c in cond_stack)
        if _is_protected_method_stmt(norm, cleaned):
            trace.append((norm, cur_conds, raw_ln.strip()))
    return trace, (branch_indent is not None or not header_done)


def _compare_method_traces(
    *,
    revision: int,
    rel_path: str,
    hunk_id: str,
    pre_trace: list[tuple[str, tuple[str, ...], str]],
    post_trace: list[tuple[str, tuple[str, ...], str]],
) -> ValidationIssue | None:
    """比较同一方法修改前后的受保护语句轨迹（存在性、条件上下文、相对顺序）。"""
    if not pre_trace:
        return None
    # 1. 有序子序列精确匹配：全部原有守卫/调用均在同一条件上下文下按原顺序保留
    p_idx = 0
    matched_post_indices: list[int] = []
    for post_i, (stmt, conds, _raw) in enumerate(post_trace):
        if p_idx < len(pre_trace) and stmt == pre_trace[p_idx][0] and conds == pre_trace[p_idx][1]:
            matched_post_indices.append(post_i)
            p_idx += 1
    if p_idx == len(pre_trace):
        # 检查是否在前置校验/原有调用之前额外插入了后续调用的重复执行（如 r205：在 validateBiz 前重复 save）
        matched_set = set(matched_post_indices)
        for post_i, (stmt, _conds, raw) in enumerate(post_trace):
            if post_i in matched_set or stmt.startswith('@branch:') or not _CALL_ORDER_LINE_RE.search(stmt):
                continue
            later_match = next(
                (m_i for m_i in matched_post_indices if m_i > post_i and post_trace[m_i][0] == stmt),
                None,
            )
            if later_match is not None and any(post_i < m_i < later_match for m_i in matched_post_indices):
                return ValidationIssue(
                    code='LOGIC_CALL_ORDER_CHANGED',
                    severity='block',
                    message=(
                        f'r{revision} `{rel_path}` 在原有校验或前置调用之前新增了重复调用（`{raw[:60]}`），'
                        '可能绕过前置校验提前产生副作用，已暂停交人工核实。'
                    ),
                    detail=f'{hunk_id} | dup-before:{raw[:80]}',
                )
        return None

    # 2. 精确诊断缺失、包裹/条件改变或顺序颠倒
    pre_stmt_counts = Counter(s for s, _c, _r in pre_trace)
    post_stmt_counts = Counter(s for s, _c, _r in post_trace)
    for stmt, _conds, raw in pre_trace:
        if post_stmt_counts[stmt] < pre_stmt_counts[stmt]:
            return ValidationIssue(
                code='LOGIC_GUARD_REMOVED',
                severity='block',
                message=(
                    f'r{revision} `{rel_path}` 会删除或修改现有校验/条件/调用语句（`{raw[:70]}`），'
                    '已暂停自动放行，请确认不会破坏目标分支原有业务规则。'
                ),
                detail=f'{hunk_id} | -{raw[:90]}',
            )

    pre_pair_counts = Counter((s, c) for s, c, _r in pre_trace)
    post_pair_counts = Counter((s, c) for s, c, _r in post_trace)
    for stmt, conds, raw in pre_trace:
        if post_pair_counts[(stmt, conds)] < pre_pair_counts[(stmt, conds)]:
            new_conds = next((c for s, c, _r in post_trace if s == stmt and c != conds), ())
            cond_hint = ' / '.join(new_conds) if new_conds else '顶层条件变化'
            return ValidationIssue(
                code='LOGIC_GUARD_WRAPPED',
                severity='block',
                message=(
                    f'r{revision} `{rel_path}` 改变了原有校验/调用的执行条件（`{raw[:60]}` → `{cond_hint[:60]}`），'
                    '可能导致原有逻辑被跳过，已暂停交人工核实。'
                ),
                detail=f'{hunk_id} | {raw[:80]}',
            )

    first_missing = pre_trace[p_idx][2][:70]
    return ValidationIssue(
        code='LOGIC_CALL_ORDER_CHANGED',
        severity='block',
        message=(
            f'r{revision} `{rel_path}` 改变了原有校验或方法调用的先后顺序（涉及 `{first_missing}`），'
            '无法自动确认副作用与执行顺序安全，已暂停交人工核实。'
        ),
        detail=f'{hunk_id} | order:{first_missing}',
    )


def _apply_hunks_to_text_for_check(
    pre_text: str,
    hunks_with_lines: list[tuple[object, int]],
) -> tuple[str | None, list[tuple[int, int]]]:
    """在内存副本上按精确行号倒序应用当前修订的候选差异块，并返回新文本及修改行区间。"""
    lines = pre_text.splitlines()
    pre_spans: list[tuple[int, int]] = []
    ordered = sorted(hunks_with_lines, key=lambda item: item[1], reverse=True)
    for hunk, match_line_1based in ordered:
        pre_lines = hunk_pre_lines(hunk)
        post_lines = tuple(ln[1:] for ln in hunk.raw_lines if ln.startswith((' ', '+')))
        start0 = int(match_line_1based) - 1
        end0 = start0 + len(pre_lines)
        if start0 < 0 or end0 > len(lines):
            return None, []
        if tuple(lines[start0:end0]) != pre_lines:
            return None, []
        # 计算排除首尾未变上下文后的真实变更行范围
        lead_ctx = 0
        for raw in hunk.raw_lines:
            if raw.startswith(' '):
                lead_ctx += 1
            else:
                break
        trail_ctx = 0
        for raw in reversed(hunk.raw_lines):
            if raw.startswith(' '):
                trail_ctx += 1
            else:
                break
        chg_start = start0 + lead_ctx
        chg_end = max(chg_start, end0 - trail_ctx)
        pre_spans.append((chg_start, chg_end))
        lines[start0:end0] = list(post_lines)
    return '\n'.join(lines), pre_spans


def _check_enclosing_methods_for_file(
    *,
    revision: int,
    rel_path: str,
    hunk_id: str,
    pre_text: str,
    hunks_with_lines: list[tuple[object, int]],
    is_python: bool,
) -> tuple[list[ValidationIssue], bool]:
    """对单文件受候选差异块影响的所有方法/函数做修改前后结构比对。

    返回 `(issues, covered_all_changed_spans)`。
    """
    post_text, pre_spans = _apply_hunks_to_text_for_check(pre_text, hunks_with_lines)
    if post_text is None:
        return [], False

    pre_lines = pre_text.splitlines()
    post_lines = post_text.splitlines()
    issues: list[ValidationIssue] = []

    if is_python:
        pre_methods, pre_trunc = _extract_python_methods_with_body(pre_text)
        post_methods, post_trunc = _extract_python_methods_with_body(post_text)
        if pre_trunc or post_trunc:
            return [ValidationIssue(
                code='LOGIC_SCOPE_SCAN_INCOMPLETE',
                severity='block',
                message=f'r{revision} `{rel_path}` 函数签名未能完整闭合解析，已暂停交人工核实。',
                detail=hunk_id,
            )], True
        post_map = {(sig, occ): (op, cl, b_op) for sig, occ, op, cl, b_op in post_methods}
        touched: dict[tuple[str, int], tuple[int, int, int]] = {}
        covered_all = True
        for s0, e0 in pre_spans:
            hit = False
            for sig, occ, op, cl, b_op in pre_methods:
                if op <= s0 <= cl or op <= e0 <= cl or (s0 <= op and cl <= e0):
                    touched[(sig, occ)] = (op, cl, b_op)
                    hit = True
            if not hit:
                covered_all = False
        for (sig, occ), (pre_op, pre_cl, pre_body_op) in touched.items():
            post_span = post_map.get((sig, occ))
            pre_trace, pre_body_trunc = _parse_python_body_trace(
                pre_lines,
                pre_op,
                pre_cl,
                body_start_line0=pre_body_op,
            )
            if pre_body_trunc:
                issues.append(ValidationIssue(
                    code='LOGIC_SCOPE_SCAN_INCOMPLETE',
                    severity='block',
                    message=f'r{revision} `{rel_path}` 函数 `{sig[:60]}` 内条件或头部未能完整闭合解析，已暂停交人工核实。',
                    detail=hunk_id,
                ))
                continue
            if post_span is None:
                if pre_trace:
                    issues.append(ValidationIssue(
                        code='LOGIC_GUARD_REMOVED',
                        severity='block',
                        message=(
                            f'r{revision} `{rel_path}` 删除或修改了现有函数签名 `{sig[:60]}`，'
                            '已暂停自动放行，请确认不会破坏目标分支原有逻辑。'
                        ),
                        detail=hunk_id,
                    ))
                continue
            post_trace, post_body_trunc = _parse_python_body_trace(
                post_lines,
                post_span[0],
                post_span[1],
                body_start_line0=post_span[2],
            )
            if post_body_trunc:
                issues.append(ValidationIssue(
                    code='LOGIC_SCOPE_SCAN_INCOMPLETE',
                    severity='block',
                    message=f'r{revision} `{rel_path}` 修改后函数 `{sig[:60]}` 内条件或头部未能完整闭合解析，已暂停交人工核实。',
                    detail=hunk_id,
                ))
                continue
            issue = _compare_method_traces(
                revision=revision,
                rel_path=rel_path,
                hunk_id=hunk_id,
                pre_trace=pre_trace,
                post_trace=post_trace,
            )
            if issue is not None:
                issues.append(issue)
        return issues, covered_all

    pre_methods, pre_trunc = _extract_brace_methods_with_body(pre_text)
    post_methods, post_trunc = _extract_brace_methods_with_body(post_text)
    if pre_trunc or post_trunc:
        return [ValidationIssue(
            code='LOGIC_SCOPE_SCAN_INCOMPLETE',
            severity='block',
            message=f'r{revision} `{rel_path}` 方法花括号结构未能完整闭合解析，已暂停交人工核实。',
            detail=hunk_id,
        )], True
    post_map = {(sig, occ): (op, cl, b_op) for sig, occ, op, cl, b_op in post_methods}
    touched_brace: dict[tuple[str, int], tuple[int, int, int]] = {}
    covered_all = True
    for s0, e0 in pre_spans:
        hit = False
        for sig, occ, op, cl, b_op in pre_methods:
            if op <= s0 <= cl or op <= e0 <= cl or (s0 <= op and cl <= e0):
                touched_brace[(sig, occ)] = (op, cl, b_op)
                hit = True
        if not hit:
            covered_all = False
    for (sig, occ), (_pre_op, pre_cl, pre_body_op) in touched_brace.items():
        post_span = post_map.get((sig, occ))
        pre_trace, pre_body_trunc = _parse_brace_body_trace(pre_lines, pre_body_op, pre_cl)
        if pre_body_trunc:
            issues.append(ValidationIssue(
                code='LOGIC_SCOPE_SCAN_INCOMPLETE',
                severity='block',
                message=f'r{revision} `{rel_path}` 方法 `{sig[:60]}` 内条件语句括号未闭合，已暂停交人工核实。',
                detail=hunk_id,
            ))
            continue
        if post_span is None:
            if pre_trace:
                issues.append(ValidationIssue(
                    code='LOGIC_GUARD_REMOVED',
                    severity='block',
                    message=(
                        f'r{revision} `{rel_path}` 删除或修改了现有方法签名 `{sig[:60]}`，'
                        '已暂停自动放行，请确认不会破坏目标分支原有逻辑。'
                    ),
                    detail=hunk_id,
                ))
            continue
        post_trace, post_body_trunc = _parse_brace_body_trace(post_lines, post_span[2], post_span[1])
        if post_body_trunc:
            issues.append(ValidationIssue(
                code='LOGIC_SCOPE_SCAN_INCOMPLETE',
                severity='block',
                message=f'r{revision} `{rel_path}` 修改后方法 `{sig[:60]}` 内条件语句括号未闭合，已暂停交人工核实。',
                detail=hunk_id,
            ))
            continue
        issue = _compare_method_traces(
            revision=revision,
            rel_path=rel_path,
            hunk_id=hunk_id,
            pre_trace=pre_trace,
            post_trace=post_trace,
        )
        if issue is not None:
            issues.append(issue)
    return issues, covered_all


def assess_target_logic_risks(
    split_assessments: tuple[RevisionSplitAssessment, ...],
    *,
    history_findings: tuple[RevisionHistoryFinding, ...] = (),
    pre_hunk_contexts: dict[str, tuple[str | None, int | None, int]] | None = None,
    target_wc_path: str = '',
    repo_uuid: str = '',
) -> tuple[ValidationIssue, ...]:
    """即使 SVN 零冲突也主动阻断可能破坏目标测试分支原有逻辑的差异块（仅检查实际拟应用的块）。"""
    issues: list[ValidationIssue] = []
    hf_by_rev = {hf.revision: hf for hf in history_findings}
    ctx_map = pre_hunk_contexts or {}

    for assessment in split_assessments:
        hf = hf_by_rev.get(assessment.revision)
        if hf is not None and hf.status == 'already_in_target':
            continue
        approved_set = set(assessment.approved_hunk_ids)
        excluded_set = set(assessment.excluded_hunk_ids)
        present_set = set(hf.present_hunk_ids) if hf is not None else set()
        missing_set = set(hf.missing_hunk_ids) if hf is not None else set()
        if hf is not None and hf.status in ('partially_in_target', 'reverted_confirmed'):
            candidate_set = (approved_set & missing_set) - excluded_set - present_set
        else:
            candidate_set = approved_set - excluded_set - present_set
        if not candidate_set:
            continue

        for fp in assessment.files:
            if fp.is_binary or fp.parse_error:
                continue
            is_python = fp.relative_path.lower().endswith('.py')
            cand_hunks = [
                h for h in fp.hunks
                if h.hunk_id in candidate_set and not h.is_config_file
            ]
            if not cand_hunks:
                continue

            # 1. 有精确目标上下文时，优先在受影响方法/函数体内做修改前后控制流与调用轨迹比对
            method_checked_hunks: set[str] = set()
            file_pre_text: str | None = None
            file_hunks_with_lines: list[tuple[object, int]] = []
            for h in cand_hunks:
                if h.old_start == 0 and h.old_count == 0:
                    continue
                ctx = ctx_map.get(h.hunk_id)
                if ctx is not None and ctx[0] is not None and ctx[1] is not None:
                    if file_pre_text is None:
                        file_pre_text = ctx[0]
                    if ctx[0] == file_pre_text:
                        file_hunks_with_lines.append((h, int(ctx[1])))

            hunk_by_id = {h.hunk_id: h for h in cand_hunks}
            if file_pre_text is not None and file_hunks_with_lines:
                method_issues, covered_all = _check_enclosing_methods_for_file(
                    revision=assessment.revision,
                    rel_path=fp.relative_path,
                    hunk_id=file_hunks_with_lines[0][0].hunk_id,
                    pre_text=file_pre_text,
                    hunks_with_lines=file_hunks_with_lines,
                    is_python=is_python,
                )
                for m_issue in method_issues:
                    detail_hid = str(m_issue.detail or '').split('|', 1)[0].strip()
                    matched_hunk = hunk_by_id.get(detail_hid) or file_hunks_with_lines[0][0]
                    issues.append(_bind_logic_risk_issue(
                        m_issue,
                        hunk=matched_hunk,
                        revision=assessment.revision,
                        rel_path=fp.relative_path,
                        target_wc_path=target_wc_path,
                        repo_uuid=repo_uuid,
                        pre_text=file_pre_text,
                    ))
                if covered_all:
                    method_checked_hunks.update(h.hunk_id for h, _ln in file_hunks_with_lines)
                if method_issues:
                    # 仍允许继续检查提前退出以外的不同块，但同一文件已阻断的不再重复报警
                    method_checked_hunks.update(h.hunk_id for h, _ln in file_hunks_with_lines)

            for hunk in cand_hunks:
                # 2. 对未能纳入方法体轨迹对比的块执行兜底差异行检查（含纯删除受保护调用与格式归一化）
                if hunk.hunk_id not in method_checked_hunks:
                    removed_norm = [
                        _normalize_stmt_keep_strings(ln, is_python=is_python)
                        for ln in hunk.removed_lines
                        if not _is_code_comment_line(ln)
                    ]
                    added_norm = [
                        _normalize_stmt_keep_strings(ln, is_python=is_python)
                        for ln in hunk.added_lines
                        if not _is_code_comment_line(ln)
                    ]
                    removed_pairs = [
                        (n, _strip_inline_code_noise(ln, is_python=is_python))
                        for ln, n in zip(
                            [l for l in hunk.removed_lines if not _is_code_comment_line(l)],
                            removed_norm,
                        )
                        if n
                    ]
                    added_counts = Counter(n for n in added_norm if n)
                    net_removed = []
                    for n_line, c_line in removed_pairs:
                        if added_counts[n_line] > 0:
                            added_counts[n_line] -= 1
                        else:
                            net_removed.append((n_line, c_line))

                    removed_guards = [
                        n_line for n_line, c_line in net_removed
                        if not _is_pure_log_stmt(n_line) and _LOGIC_GUARD_LINE_RE.search(c_line)
                    ]
                    if removed_guards:
                        sample = removed_guards[0][:90]
                        issues.append(_bind_logic_risk_issue(
                            ValidationIssue(
                                code='LOGIC_GUARD_REMOVED',
                                severity='block',
                                message=(
                                    f'r{assessment.revision} `{hunk.relative_path}` 会删除或修改现有条件/校验/过滤/返回逻辑，'
                                    '已暂停自动放行，请确认不会破坏目标分支原有业务规则。'
                                ),
                                detail=f'{hunk.hunk_id} | -{sample}',
                            ),
                            hunk=hunk,
                            revision=assessment.revision,
                            rel_path=fp.relative_path,
                            target_wc_path=target_wc_path,
                            repo_uuid=repo_uuid,
                            pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                        ))
                        continue

                    removed_calls = [
                        n_line for n_line, c_line in net_removed
                        if not _is_pure_log_stmt(n_line) and _CALL_ORDER_LINE_RE.search(c_line)
                    ]
                    if removed_calls:
                        if any(added_norm):
                            issues.append(_bind_logic_risk_issue(
                                ValidationIssue(
                                    code='LOGIC_CALL_ORDER_CHANGED',
                                    severity='block',
                                    message=(
                                        f'r{assessment.revision} `{hunk.relative_path}` 修改了现有方法调用语句，'
                                        '无法自动确认副作用与调用顺序安全，已暂停交人工核实。'
                                    ),
                                    detail=hunk.hunk_id,
                                ),
                                hunk=hunk,
                                revision=assessment.revision,
                                rel_path=fp.relative_path,
                                target_wc_path=target_wc_path,
                                repo_uuid=repo_uuid,
                                pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                            ))
                        else:
                            issues.append(_bind_logic_risk_issue(
                                ValidationIssue(
                                    code='LOGIC_GUARD_REMOVED',
                                    severity='block',
                                    message=(
                                        f'r{assessment.revision} `{hunk.relative_path}` 删除了现有方法调用语句（`{removed_calls[0][:70]}`），'
                                        '已暂停自动放行，请确认不会破坏目标分支原有业务规则。'
                                    ),
                                    detail=f'{hunk.hunk_id} | -{removed_calls[0][:90]}',
                                ),
                                hunk=hunk,
                                revision=assessment.revision,
                                rel_path=fp.relative_path,
                                target_wc_path=target_wc_path,
                                repo_uuid=repo_uuid,
                                pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                            ))
                        continue

                    added_guards = [
                        n for n, ln in zip(
                            added_norm,
                            [l for l in hunk.added_lines if not _is_code_comment_line(l)],
                        )
                        if n and not _is_pure_log_stmt(n) and _LOGIC_GUARD_LINE_RE.search(_strip_inline_code_noise(ln, is_python=is_python))
                    ]
                    if added_guards and net_removed:
                        issues.append(_bind_logic_risk_issue(
                            ValidationIssue(
                                code='LOGIC_PRESERVATION_REVIEW',
                                severity='block',
                                message=(
                                    f'r{assessment.revision} `{hunk.relative_path}` 在修改现有代码的同时调整了判断或过滤逻辑，'
                                    '无法自动确认保留目标分支原行为，已暂停交人工核实。'
                                ),
                                detail=f'{hunk.hunk_id} | +{added_guards[0][:90]}',
                            ),
                            hunk=hunk,
                            revision=assessment.revision,
                            rel_path=fp.relative_path,
                            target_wc_path=target_wc_path,
                            repo_uuid=repo_uuid,
                            pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                        ))
                        continue

                    wrapped_ctx = _detect_added_branch_wrap(hunk.raw_lines, is_python=is_python)
                    if wrapped_ctx is not None:
                        issues.append(_bind_logic_risk_issue(
                            ValidationIssue(
                                code='LOGIC_GUARD_WRAPPED',
                                severity='block',
                                message=(
                                    f'r{assessment.revision} `{hunk.relative_path}` 新增条件分支包裹现有代码（如 `{wrapped_ctx}`），'
                                    '可能导致原有校验或调用被跳过，已暂停交人工核实。'
                                ),
                                detail=f'{hunk.hunk_id} | {wrapped_ctx}',
                            ),
                            hunk=hunk,
                            revision=assessment.revision,
                            rel_path=fp.relative_path,
                            target_wc_path=target_wc_path,
                            repo_uuid=repo_uuid,
                            pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                        ))
                        continue

                    # 兜底安全阀：无法归属到已识别方法体时，若差异块同时删除并重加了受保护调用/条件（防文本数量抵消漏报移动或重缩进）
                    if _fallback_protected_rearranged_or_branch_changed(hunk, is_python=is_python):
                        issues.append(_bind_logic_risk_issue(
                            ValidationIssue(
                                code='LOGIC_PRESERVATION_REVIEW',
                                severity='block',
                                message=(
                                    f'r{assessment.revision} `{hunk.relative_path}` 无法完整识别所属方法/分支范围，'
                                    '且差异涉及原有校验/条件或调用语句的重排/缩进/分支调整，已暂停交人工核实。'
                                ),
                                detail=hunk.hunk_id,
                            ),
                            hunk=hunk,
                            revision=assessment.revision,
                            rel_path=fp.relative_path,
                            target_wc_path=target_wc_path,
                            repo_uuid=repo_uuid,
                            pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                        ))
                        continue

                # 3. 无论是否命中方法轨迹对比，均继续检查纯新增提前退出/跳过（含扫描上限截断保护）
                bypass = _detect_early_exit_bypass(hunk, pre_context=ctx_map.get(hunk.hunk_id))
                if bypass is not None:
                    code, msg, detail = bypass
                    issues.append(_bind_logic_risk_issue(
                        ValidationIssue(
                            code=code,
                            severity='block',
                            message=msg,
                            detail=detail,
                        ),
                        hunk=hunk,
                        revision=assessment.revision,
                        rel_path=fp.relative_path,
                        target_wc_path=target_wc_path,
                        repo_uuid=repo_uuid,
                        pre_text=(ctx_map.get(hunk.hunk_id) or (None,))[0],
                    ))
    return tuple(issues)


def _fallback_protected_rearranged_or_branch_changed(hunk, *, is_python: bool) -> bool:
    """在无法归属到完整方法体时，防止相同受保护语句被删除后异位/换缩进/加分支重插而被计数抵消。"""
    rem_lines = [ln for ln in hunk.removed_lines if not _is_code_comment_line(ln)]
    add_lines = [ln for ln in hunk.added_lines if not _is_code_comment_line(ln)]
    if not rem_lines:
        return False
    rem_prot = [
        (len(ln) - len(ln.lstrip(' \t')), _normalize_stmt_keep_strings(ln, is_python=is_python))
        for ln in rem_lines
        if _is_protected_method_stmt(
            _normalize_stmt_keep_strings(ln, is_python=is_python),
            _strip_inline_code_noise(ln, is_python=is_python),
        )
    ]
    if not rem_prot:
        return False
    add_prot = [
        (len(ln) - len(ln.lstrip(' \t')), _normalize_stmt_keep_strings(ln, is_python=is_python))
        for ln in add_lines
        if _is_protected_method_stmt(
            _normalize_stmt_keep_strings(ln, is_python=is_python),
            _strip_inline_code_noise(ln, is_python=is_python),
        )
    ]
    rem_seq = [s for _ind, s in rem_prot]
    add_seq = [s for _ind, s in add_prot]
    # 相对顺序变化或缩进发生变化或同时新增了分支条件 -> 无法自动证实等价，交人工核实
    p_idx = 0
    for s in add_seq:
        if p_idx < len(rem_seq) and s == rem_seq[p_idx]:
            p_idx += 1
    if p_idx != len(rem_seq):
        return True
    if rem_prot != add_prot:
        # 仅忽略空白且缩进一致的纯格式调整
        rem_ind_map = Counter(rem_prot)
        add_ind_map = Counter(add_prot)
        if any(add_ind_map[k] < v for k, v in rem_ind_map.items()):
            return True
    if any(_BRANCH_START_RE.match(_strip_inline_code_noise(ln, is_python=is_python).strip()) for ln in add_lines):
        return True
    return False
