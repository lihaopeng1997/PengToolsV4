# -*- coding: utf-8 -*-
"""Stage 1 手动选版与任务上下文状态机（纯 Python，无 Qt 依赖）。

核心不变式：
1. 新任务默认零勾选；
2. 翻页与筛选只改变展示，绝不修改已选修订号集合；
3. 被筛选隐藏的已选项必须继续出现在选版汇总中；
4. 切换项目、方向、源地址或目标时，清空旧选择、旧日志与旧预检结论；
5. 预检后任何选版改动都会使旧预检失效，必须重新预检。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tools.code_merge.models import (
    CONFIG_TRIAGE_ACTIONS,
    ConfigTriageDecision,
    ConfigTriageItem,
    Stage1PreflightReport,
    Stage2AnalysisReport,
    Stage2ScanCache,
    SvnLogEntry,
    SvnTargetInfo,
)
from tools.code_merge.preflight import build_execution_batches
from tools.code_merge.svn_readonly import normalize_svn_url


@dataclass
class LogFilterCriteria:
    """只影响列表展示的筛选条件。"""

    keyword: str = ''
    author: str = ''
    date_from: str = ''  # YYYY-MM-DD
    date_to: str = ''    # YYYY-MM-DD

    def is_active(self) -> bool:
        return bool(
            self.keyword.strip()
            or self.author.strip()
            or self.date_from.strip()
            or self.date_to.strip()
        )

    def matches(self, entry: SvnLogEntry) -> bool:
        author_q = self.author.strip().casefold()
        if author_q and author_q not in (entry.author or '').casefold():
            return False

        entry_day = str(entry.date or '')[:10]
        date_from = self.date_from.strip()
        if date_from and entry_day and entry_day < date_from:
            return False
        date_to = self.date_to.strip()
        if date_to and entry_day and entry_day > date_to:
            return False

        kw = self.keyword.strip().casefold()
        if kw:
            rev_tokens = f'r{entry.revision} {entry.revision}'
            paths_blob = ' '.join(item.path for item in entry.changed_paths)
            haystack = ' '.join((
                rev_tokens,
                entry.author or '',
                entry.message or '',
                paths_blob,
            )).casefold()
            if not all(part in haystack for part in kw.split()):
                return False
        return True


@dataclass
class MergeSelectionSession:
    """Stage 1 任务上下文与手动选版状态。"""

    project_id: str = ''
    direction_id: str = ''
    target_wc_path: str = ''
    target_url: str = ''
    source_url: str = ''
    source_info: SvnTargetInfo | None = None
    confirmed_direction_pair: tuple[str, str] | None = None
    log_entries: list[SvnLogEntry] = field(default_factory=list)
    selected_revisions: set[int] = field(default_factory=set)
    filter_criteria: LogFilterCriteria = field(default_factory=LogFilterCriteria)
    preflight_report: Stage1PreflightReport | None = None
    stage2_report: Stage2AnalysisReport | None = None
    excluded_hunk_ids: set[str] = field(default_factory=set)
    confirmed_revert_revs: set[int] = field(default_factory=set)
    confirmed_revert_bindings: dict[int, tuple] = field(default_factory=dict)
    stage2_revert_evidence_snapshots: dict[int, tuple] = field(default_factory=dict)
    confirmed_logic_risk_ids: set[str] = field(default_factory=set)
    confirmed_logic_risk_bindings: dict[str, tuple[str, str, str, str]] = field(default_factory=dict)
    stage2_logic_risk_snapshots: dict[str, tuple[str, str, str, str]] = field(default_factory=dict)
    confirmed_suspected_ids: set[str] = field(default_factory=set)
    config_decisions: dict[str, ConfigTriageDecision] = field(default_factory=dict)
    stage2_scan_cache: Stage2ScanCache = field(default_factory=Stage2ScanCache)
    stage2_model_profile_snapshot: tuple[str, ...] | None = None
    stage2_model_profile_invalidated: bool = False
    has_more_logs: bool = False

    def reset_task_context(
        self,
        *,
        project_id: str | None = None,
        direction_id: str | None = None,
        target_wc_path: str | None = None,
        target_url: str | None = None,
        source_url: str | None = None,
    ) -> None:
        """切换项目、方向、源地址或目标时调用：强制清空旧选择与旧预检结果。"""
        if project_id is not None:
            self.project_id = str(project_id).strip()
        if direction_id is not None:
            self.direction_id = str(direction_id).strip()
        if target_wc_path is not None:
            self.target_wc_path = str(target_wc_path).strip()
        if target_url is not None:
            self.target_url = normalize_svn_url(target_url) if str(target_url).strip() else ''
        if source_url is not None:
            self.source_url = normalize_svn_url(source_url) if str(source_url).strip() else ''
        self.source_info = None
        self.confirmed_direction_pair = None
        self.log_entries.clear()
        self.selected_revisions.clear()
        self.preflight_report = None
        self.clear_stage2_state()
        self.has_more_logs = False

    def set_loaded_logs(
        self,
        source_info: SvnTargetInfo,
        entries: list[SvnLogEntry],
        *,
        append: bool = False,
        page_limit: int = 100,
        preserve_selection: bool = False,
    ) -> None:
        """写入新加载或翻页追加的日志。

        - 首次加载新源分支或明确重置（append=False 且 preserve_selection=False）：强制零勾选并清空旧预检；
        - 刷新同一源分支（append=False 且 preserve_selection=True）：保留当前实时选版与仍有效的差异块排除项；
          若源 HEAD 或仓库 UUID 变化，则作废旧预检与旧审批（保留排除项不扩大范围），要求显式重新核验；
        - 翻页加载（append=True）：保留已有勾选与已有条目，仅追加更早的历史记录。
        """
        if not append:
            if preserve_selection and self.source_url and source_info.url:
                from tools.code_merge.svn_readonly import canonical_svn_url
                try:
                    same_url = canonical_svn_url(source_info.url) == canonical_svn_url(self.source_url)
                except ValueError:
                    same_url = source_info.url.strip().rstrip('/') == self.source_url.strip().rstrip('/')
                prior_info = self.source_info or (self.preflight_report.source_info if self.preflight_report else None)
                same_uuid = (
                    prior_info is None
                    or not prior_info.repo_uuid
                    or not source_info.repo_uuid
                    or prior_info.repo_uuid == source_info.repo_uuid
                )
                if same_url and same_uuid:
                    self.source_info = source_info
                    self.source_url = source_info.url or self.source_url
                    self.log_entries = list(entries)
                    head_unchanged = (
                        prior_info is not None
                        and int(prior_info.revision) == int(source_info.revision)
                        and bool(prior_info.repo_uuid)
                        and prior_info.repo_uuid == source_info.repo_uuid
                    )
                    if not head_unchanged:
                        self.preflight_report = None
                        self.stage2_report = None
                        self.confirmed_revert_revs.clear()
                        self.confirmed_revert_bindings.clear()
                        self.stage2_revert_evidence_snapshots.clear()
                        self.confirmed_suspected_ids.clear()
                        self.config_decisions.clear()
                        self.stage2_scan_cache = Stage2ScanCache()
                        self.stage2_model_profile_snapshot = None
                        self.stage2_model_profile_invalidated = False
                    self.has_more_logs = bool(entries) and len(entries) >= int(page_limit)
                    return

            self.source_info = source_info
            self.source_url = source_info.url or self.source_url
            self.log_entries = list(entries)
            self.selected_revisions.clear()
            self.preflight_report = None
            self.clear_stage2_state()
        else:
            existing_revs = {item.revision for item in self.log_entries}
            for item in entries:
                if item.revision not in existing_revs:
                    self.log_entries.append(item)
                    existing_revs.add(item.revision)
        self.has_more_logs = bool(entries) and len(entries) >= int(page_limit)

    def oldest_loaded_revision(self) -> int | None:
        if not self.log_entries:
            return None
        return min(item.revision for item in self.log_entries)

    def set_filter(
        self,
        *,
        keyword: str | None = None,
        author: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> None:
        """更新展示筛选条件：绝不修改已勾选版本集合，也不使已通过的选版丢失。"""
        if keyword is not None:
            self.filter_criteria.keyword = keyword
        if author is not None:
            self.filter_criteria.author = author
        if date_from is not None:
            self.filter_criteria.date_from = date_from
        if date_to is not None:
            self.filter_criteria.date_to = date_to

    def filtered_entries(self) -> list[SvnLogEntry]:
        return [entry for entry in self.log_entries if self.filter_criteria.matches(entry)]

    def set_revision_selected(self, revision: int, selected: bool) -> bool:
        """勾选或取消勾选单个版本；状态变化时自动作废旧预检。"""
        rev = int(revision)
        if rev <= 0:
            return False
        before = rev in self.selected_revisions
        if selected:
            self.selected_revisions.add(rev)
        else:
            self.selected_revisions.discard(rev)
        changed = (rev in self.selected_revisions) != before
        if changed:
            self.preflight_report = None
            self.invalidate_stage2_approvals(preserve_exclusions=True)
        return changed

    def clear_selection(self) -> None:
        if self.selected_revisions or self.preflight_report is not None or self.stage2_report is not None:
            self.selected_revisions.clear()
            self.preflight_report = None
            self.clear_stage2_state()

    def ordered_selected_revisions(self) -> tuple[int, ...]:
        return tuple(sorted(self.selected_revisions))

    def hidden_selected_revisions(self) -> tuple[int, ...]:
        visible_revs = {entry.revision for entry in self.filtered_entries()}
        return tuple(sorted(rev for rev in self.selected_revisions if rev not in visible_revs))

    def execution_batches(self) -> tuple[tuple[int, ...], ...]:
        return build_execution_batches(self.selected_revisions)

    def entries_by_revision(self) -> dict[int, SvnLogEntry]:
        return {entry.revision: entry for entry in self.log_entries}

    def set_preflight_report(
        self,
        report: Stage1PreflightReport | None,
        *,
        preserve_exclusions: bool | None = None,
    ) -> None:
        self.preflight_report = report
        if report is None or not report.passed:
            keep_exc = False
            if preserve_exclusions is not None:
                keep_exc = bool(preserve_exclusions)
            elif report is not None:
                keep_exc = self._preflight_matches_current_context(report)
            if keep_exc:
                self.invalidate_stage2_approvals(preserve_exclusions=True)
            else:
                self.clear_stage2_state()

    def selection_summary_text(self) -> str:
        revs = self.ordered_selected_revisions()
        if not revs:
            return '未勾选任何版本（必须手动勾选至少一个 SVN 提交版本）'
        seq = ' → '.join(f'r{r}' for r in revs)
        hidden = self.hidden_selected_revisions()
        hidden_note = f'（其中 {len(hidden)} 个被当前筛选隐藏）' if hidden else ''
        return f'已选 {len(revs)} 个版本：{seq}{hidden_note}'

    def merge_gate_status(self) -> tuple[bool, str]:
        """判断当前是否满足进入合并执行的选版与 Stage 1 预检闸门。"""
        revs = self.ordered_selected_revisions()
        if not revs:
            return False, '未勾选 SVN 提交版本：请先从左侧日志手动勾选至少一个版本。'
        if self.preflight_report is None:
            return False, '选版已变更或尚未预检：请先执行只读预检核验。'
        if self.preflight_report.selected_revisions != revs:
            return False, '选版与上次预检结果不一致，请重新执行预检。'
        if not self.preflight_report.passed:
            first_block = self.preflight_report.blocking_issues[0] if self.preflight_report.blocking_issues else None
            return False, (first_block.message if first_block else '预检未通过，禁止继续。')
        if self.stage2_report is not None:
            verdict, reason = self.stage2_report.evaluate_verdict(self.confirmed_suspected_ids)
            return verdict == 'passed', reason
        return True, f'Stage 1 预检通过（已核清 {len(revs)} 个版本，批次 {len(self.preflight_report.execution_batches)} 个；可执行 Stage 2 深度核查）'

    def clear_stage2_state(self) -> None:
        """清空 Stage 2 报告、可续扫缓存、模型配置快照与全部人工裁决状态（选版/上下文变更时调用）。"""
        self.stage2_report = None
        self.excluded_hunk_ids.clear()
        self.confirmed_revert_revs.clear()
        self.confirmed_revert_bindings.clear()
        self.stage2_revert_evidence_snapshots.clear()
        self.confirmed_logic_risk_ids.clear()
        self.confirmed_logic_risk_bindings.clear()
        self.stage2_logic_risk_snapshots.clear()
        self.confirmed_suspected_ids.clear()
        self.config_decisions.clear()
        self.stage2_scan_cache = Stage2ScanCache()
        self.stage2_model_profile_snapshot = None
        self.stage2_model_profile_invalidated = False

    def set_stage2_report(self, report: Stage2AnalysisReport | None) -> None:
        self.stage2_report = report
        if report is not None:
            # P1-01：独立保存各回退版本的证据快照，支持用户连续勾选确认多个回退版本，无需反复重查
            self.stage2_revert_evidence_snapshots.clear()
            for hf in report.history_findings:
                if hf.status == 'reverted_confirmed':
                    binding = self._build_revert_confirmation_binding(hf.revision)
                    if binding is not None:
                        self.stage2_revert_evidence_snapshots[hf.revision] = binding
            # Stage 3B：同步缓存可确认 LOGIC_* 风险快照，支持一次连续勾选多项后再统一复核
            self.stage2_logic_risk_snapshots.clear()
            for issue in report.confirmable_logic_risks():
                self.stage2_logic_risk_snapshots[issue.confirmation_id] = (
                    issue.risk_hunk_id,
                    issue.code,
                    issue.target_snapshot_sha256,
                    issue.source_diff_fingerprint,
                )

    def set_hunk_excluded(self, hunk_id: str, excluded: bool) -> bool:
        hid = str(hunk_id or '').strip()
        if not hid:
            return False
        before = hid in self.excluded_hunk_ids
        if excluded:
            self.excluded_hunk_ids.add(hid)
        else:
            self.excluded_hunk_ids.discard(hid)
        changed = (hid in self.excluded_hunk_ids) != before
        if changed:
            # 调整差异块勾选范围时，关联配置裁决、历史回退确认、逻辑风险确认与快照全部立即失效（P1-01）
            self._invalidate_config_decisions_for_hunk(hid)
            self.confirmed_revert_revs.clear()
            self.confirmed_revert_bindings.clear()
            self.stage2_revert_evidence_snapshots.clear()
            self.confirmed_logic_risk_ids.clear()
            self.confirmed_logic_risk_bindings.clear()
            self.stage2_logic_risk_snapshots.clear()
            self.stage2_report = None
        return changed

    def set_revert_confirmed(self, revision: int, confirmed: bool) -> bool:
        rev = int(revision)
        before = rev in self.confirmed_revert_revs
        if confirmed:
            # P1-01：必须先生成有效绑定（源自当前报告或同轮保留的独立证据快照）；无有效绑定禁止记为已确认
            binding = self._build_revert_confirmation_binding(rev)
            if binding is None:
                return False
            self.confirmed_revert_revs.add(rev)
            self.confirmed_revert_bindings[rev] = binding
        else:
            self.confirmed_revert_revs.discard(rev)
            self.confirmed_revert_bindings.pop(rev, None)
        changed = (rev in self.confirmed_revert_revs) != before
        if changed:
            self.stage2_report = None
        return changed

    def set_suspected_confirmed(self, finding_id: str, confirmed: bool) -> bool:
        fid = str(finding_id or '').strip()
        if not fid:
            return False
        before = fid in self.confirmed_suspected_ids
        if confirmed:
            self.confirmed_suspected_ids.add(fid)
        else:
            self.confirmed_suspected_ids.discard(fid)
        changed = (fid in self.confirmed_suspected_ids) != before
        if changed:
            self.stage2_report = None
        return changed

    def set_config_decision(
        self,
        item: ConfigTriageItem,
        action: str,
        *,
        approved_hunk_ids: tuple[str, ...] | None = None,
    ) -> bool:
        """记录或清除配置文件的结构化人工裁决，并同步受控差异块范围。"""
        act = str(action or '').strip()
        if not act:
            removed = self.config_decisions.pop(item.item_id, None) is not None
            if removed:
                self.stage2_report = None
            return removed
        if act not in CONFIG_TRIAGE_ACTIONS:
            return False

        item_hunks = tuple(item.hunk_ids)
        excluded_before = frozenset(self.excluded_hunk_ids)
        if act == 'keep_target':
            for hid in item_hunks:
                self.excluded_hunk_ids.add(hid)
            bound_approved: tuple[str, ...] = ()
        elif act == 'merge_all':
            for hid in item_hunks:
                self.excluded_hunk_ids.discard(hid)
            bound_approved = item_hunks
        elif act == 'merge_selected_hunks':
            # P1-04：绝不默认沿用“全部未排除块”，必须明确传入批准的新增差异块，且全部必须为 add_only（纯新增）！
            if approved_hunk_ids is None:
                return False
            chosen_list = [hid for hid in item_hunks if hid in set(approved_hunk_ids)]
            if not chosen_list:
                return False
            if any(item.kind_of_hunk(hid) != 'add_only' for hid in chosen_list):
                return False
            chosen = tuple(chosen_list)
            for hid in item_hunks:
                if hid in chosen:
                    self.excluded_hunk_ids.discard(hid)
                else:
                    self.excluded_hunk_ids.add(hid)
            bound_approved = chosen
        else:  # 'defer'
            bound_approved = ()

        decision = ConfigTriageDecision(
            item_id=item.item_id,
            revision=item.revision,
            relative_path=item.relative_path,
            action=act,
            approved_hunk_ids=bound_approved,
            target_snapshot_sha256=item.target_snapshot_sha256,
            source_diff_sha256=item.source_diff_sha256,
        )
        old = self.config_decisions.get(item.item_id)
        if old == decision:
            return False
        self.config_decisions[item.item_id] = decision
        if frozenset(self.excluded_hunk_ids) != excluded_before:
            self.confirmed_revert_revs.clear()
            self.confirmed_revert_bindings.clear()
            self.stage2_revert_evidence_snapshots.clear()
        self.stage2_report = None
        return True

    def _invalidate_config_decisions_for_hunk(self, hunk_id: str) -> None:
        """当用户修改某个差异块勾选状态时，立即作废绑定到同一版本/文件的配置裁决。"""
        if not self.config_decisions:
            return
        # hunk_id 格式为 r{rev}:{relative_path}#H{idx}
        rev_part, _, rest = hunk_id.partition(':')
        rel_part = rest.rsplit('#H', 1)[0] if '#H' in rest else rest
        try:
            hunk_rev = int(rev_part[1:]) if rev_part.startswith('r') else None
        except ValueError:
            hunk_rev = None
        stale_keys = [
            key
            for key, dec in self.config_decisions.items()
            if (hunk_id in dec.approved_hunk_ids)
            or (hunk_rev is not None and dec.revision == hunk_rev and dec.relative_path == rel_part)
        ]
        for key in stale_keys:
            self.config_decisions.pop(key, None)

    def stage2_verdict_status(self) -> tuple[str, str]:
        """实时返回 Stage 2 四态核查结论（含最新人工疑似与 LOGIC_* 确认状态）。"""
        if self.stage2_report is None:
            return 'not_run', '尚未执行 Stage 2 深度核查。'
        return self.stage2_report.evaluate_verdict(
            self.confirmed_suspected_ids,
            self.confirmed_logic_risk_ids,
        )

    def _build_revert_confirmation_binding(self, revision: int) -> tuple | None:
        """为指定修订生成绑定实际批准差异块、目标工作副本快照及回退证据的不可伪造确认键（P1-01）。"""
        rep = self.stage2_report
        if rep is None:
            return self.stage2_revert_evidence_snapshots.get(revision)
        sa = next((a for a in rep.split_assessments if a.revision == revision), None)
        hf = next((h for h in rep.history_findings if h.revision == revision), None)
        if sa is None or hf is None or hf.status != 'reverted_confirmed':
            return None
        pf = self.preflight_report
        wc_snap = pf.target_wc_snapshot if pf is not None else None
        target_key = (
            f'{wc_snap.info.url}@r{wc_snap.info.revision}'
            if wc_snap is not None
            else rep.target_url
        )
        return (
            tuple(sa.approved_hunk_ids),
            target_key,
            hf.first_merge_rev,
            hf.revert_rev,
            tuple(hf.reverted_hunk_ids),
        )

    def set_revisions_batch(self, revisions: object) -> bool:
        """从版本号文本框同步精确修订集合；集合变化时立即作废旧预览。"""
        new_set = {int(r) for r in (revisions or ()) if int(r) > 0}
        if new_set == self.selected_revisions:
            return False
        self.selected_revisions = new_set
        self.preflight_report = None
        self.invalidate_stage2_approvals(preserve_exclusions=True)
        return True

    def set_direction_confirmed(self, source_url: str, target_url: str, confirmed: bool) -> bool:
        """仅针对当前特殊/非标准分支名确认实际源与目标地址，换址后自动失效。"""
        from tools.code_merge.svn_readonly import canonical_svn_url

        if not confirmed:
            changed = self.confirmed_direction_pair is not None
            self.confirmed_direction_pair = None
            if changed:
                self.preflight_report = None
                self.invalidate_stage2_approvals(preserve_exclusions=True)
            return changed
        try:
            pair = (canonical_svn_url(source_url), canonical_svn_url(target_url))
        except ValueError:
            pair = (normalize_svn_url(source_url), normalize_svn_url(target_url))
        if not pair[0] or not pair[1]:
            return False
        if self.confirmed_direction_pair == pair:
            return False
        self.confirmed_direction_pair = pair
        self.preflight_report = None
        self.invalidate_stage2_approvals(preserve_exclusions=True)
        return True

    def invalidate_stage2_approvals(self, *, preserve_exclusions: bool = True) -> None:
        """作废旧 Stage 2 报告与正向确认审批；默认保留用户明确排除的差异块。"""
        self.stage2_report = None
        if not preserve_exclusions:
            self.excluded_hunk_ids.clear()
        self.confirmed_revert_revs.clear()
        self.confirmed_revert_bindings.clear()
        self.stage2_revert_evidence_snapshots.clear()
        self.confirmed_logic_risk_ids.clear()
        self.confirmed_logic_risk_bindings.clear()
        self.stage2_logic_risk_snapshots.clear()
        self.confirmed_suspected_ids.clear()
        self.config_decisions.clear()
        self.stage2_scan_cache = Stage2ScanCache()
        self.stage2_model_profile_snapshot = None
        self.stage2_model_profile_invalidated = False

    def _preflight_matches_current_context(self, report: Stage1PreflightReport) -> bool:
        """判断失败的预检报告是否仍对应当前同一源、目标目录/地址与修订集合。"""
        if tuple(report.selected_revisions) != self.ordered_selected_revisions():
            return False
        if self.target_wc_path and report.target_wc_path:
            if report.target_wc_path.strip() != self.target_wc_path.strip():
                return False
        from tools.code_merge.svn_readonly import canonical_svn_url
        if self.source_url and report.source_url:
            try:
                if canonical_svn_url(report.source_url) != canonical_svn_url(self.source_url):
                    return False
            except ValueError:
                if report.source_url.strip().rstrip('/') != self.source_url.strip().rstrip('/'):
                    return False
        if self.target_url and report.target_url:
            try:
                if canonical_svn_url(report.target_url) != canonical_svn_url(self.target_url):
                    return False
            except ValueError:
                if report.target_url.strip().rstrip('/') != self.target_url.strip().rstrip('/'):
                    return False
        return True

    def set_logic_risk_confirmed(self, confirmation_id: str, confirmed: bool) -> bool:
        """勾选或取消可确认 LOGIC_* 风险：复用当轮快照缓存支持连续多选，变更后置空 stage2_report 强制重核。"""
        cid = str(confirmation_id or '').strip()
        if not cid:
            return False
        before = cid in self.confirmed_logic_risk_ids
        if confirmed:
            binding = self.stage2_logic_risk_snapshots.get(cid)
            if binding is None:
                return False
            self.confirmed_logic_risk_ids.add(cid)
            self.confirmed_logic_risk_bindings[cid] = binding
        else:
            self.confirmed_logic_risk_ids.discard(cid)
            self.confirmed_logic_risk_bindings.pop(cid, None)
        changed = (cid in self.confirmed_logic_risk_ids) != before
        if changed:
            self.stage2_report = None
        return changed


def _hunk_revision(hunk_id: str) -> int | None:
    """从 `r105:path#H1` 提取修订号（非法格式返回 None）。"""
    rev_part, sep, _rest = str(hunk_id or '').partition(':')
    if not sep or not rev_part.startswith('r'):
        return None
    digits = rev_part[1:]
    if digits.isascii() and digits.isdigit():
        return int(digits)
    return None
