# -*- coding: utf-8 -*-
"""AI 代码合并核心数据结构（无 QWidget 依赖）。"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os


DEFAULT_DIRECTION_ID = 'dev-to-int'
DEFAULT_SOURCE_ROLE = 'DEV'
DEFAULT_TARGET_ROLE = 'INT'

# Stage 3B 允许绑定指纹后人工勾选确认的逻辑风险码（扫描截断保持硬阻断不可勾选）
CONFIRMABLE_LOGIC_RISK_CODES = frozenset({
    'LOGIC_GUARD_REMOVED',
    'LOGIC_CALL_ORDER_CHANGED',
    'LOGIC_PRESERVATION_REVIEW',
    'LOGIC_GUARD_WRAPPED',
    'LOGIC_EARLY_EXIT_BYPASS',
    'NATIVE_MERGE_CONFLICT_POSSIBLE',
})
NON_CONFIRMABLE_LOGIC_RISK_CODES = frozenset({
    'LOGIC_SCOPE_SCAN_INCOMPLETE',
})


def compute_logic_risk_confirmation_id(
    *,
    hunk_id: str,
    issue_code: str,
    target_snapshot_sha256: str,
    source_diff_fingerprint: str,
) -> str:
    """基于差异块 ID、风险码、目标文件快照 SHA-256 与源差异指纹计算无明文 64 位绑定确认键。"""
    payload = {
        'hunk_id': str(hunk_id or '').strip(),
        'issue_code': str(issue_code or '').strip(),
        'target_snapshot_sha256': str(target_snapshot_sha256 or '').strip(),
        'source_diff_fingerprint': str(source_diff_fingerprint or '').strip(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class DirectionRule:
    """单个项目内允许的单向合并规则（默认仅配置 DEV → INT）。"""

    rule_id: str
    label: str
    source_role: str
    target_role: str
    target_svn_url: str
    target_wc_path: str
    source_url_prefixes: tuple[str, ...] = ()
    enabled: bool = True

    def to_dict(self) -> dict:
        return {
            'rule_id': self.rule_id,
            'label': self.label,
            'source_role': self.source_role,
            'target_role': self.target_role,
            'target_svn_url': self.target_svn_url,
            'target_wc_path': self.target_wc_path,
            'source_url_prefixes': list(self.source_url_prefixes),
            'enabled': bool(self.enabled),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'DirectionRule':
        raw = data if isinstance(data, dict) else {}
        source_role = str(raw.get('source_role') or DEFAULT_SOURCE_ROLE).strip() or DEFAULT_SOURCE_ROLE
        target_role = str(raw.get('target_role') or DEFAULT_TARGET_ROLE).strip() or DEFAULT_TARGET_ROLE
        default_label = f'{source_role} → {target_role}'
        prefixes_raw = raw.get('source_url_prefixes') or []
        if isinstance(prefixes_raw, str):
            prefixes = tuple(p.strip() for p in prefixes_raw.splitlines() if p.strip())
        elif isinstance(prefixes_raw, (list, tuple)):
            prefixes = tuple(str(p or '').strip() for p in prefixes_raw if str(p or '').strip())
        else:
            prefixes = ()
        return cls(
            rule_id=str(raw.get('rule_id') or DEFAULT_DIRECTION_ID).strip() or DEFAULT_DIRECTION_ID,
            label=str(raw.get('label') or default_label).strip() or default_label,
            source_role=source_role,
            target_role=target_role,
            target_svn_url=str(raw.get('target_svn_url') or '').strip(),
            target_wc_path=str(raw.get('target_wc_path') or '').strip(),
            source_url_prefixes=prefixes,
            enabled=bool(raw.get('enabled', True)),
        )


@dataclass(frozen=True)
class MergeProjectConfig:
    """项目级合并配置：按项目隔离许可方向、仓库归属、获准内网模型与专用目标工作副本。"""

    project_id: str
    name: str
    repo_uuid: str = ''
    repo_root_url: str = ''
    project_path_prefix: str = ''
    directions: tuple[DirectionRule, ...] = ()
    notes: str = ''
    approved_model_id: str = ''
    approved_model_hosts: tuple[str, ...] = ()

    def enabled_directions(self) -> tuple[DirectionRule, ...]:
        return tuple(rule for rule in self.directions if rule.enabled)

    def get_direction(self, rule_id: str) -> DirectionRule | None:
        key = str(rule_id or '').strip()
        for rule in self.directions:
            if rule.rule_id == key:
                return rule
        return None

    def to_dict(self) -> dict:
        return {
            'project_id': self.project_id,
            'name': self.name,
            'repo_uuid': self.repo_uuid,
            'repo_root_url': self.repo_root_url,
            'project_path_prefix': self.project_path_prefix,
            'directions': [rule.to_dict() for rule in self.directions],
            'notes': self.notes,
            'approved_model_id': self.approved_model_id,
            'approved_model_hosts': list(self.approved_model_hosts),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'MergeProjectConfig':
        raw = data if isinstance(data, dict) else {}
        raw_dirs = raw.get('directions') or []
        directions = tuple(
            DirectionRule.from_dict(item)
            for item in raw_dirs
            if isinstance(item, dict)
        )
        hosts_raw = raw.get('approved_model_hosts') or []
        if isinstance(hosts_raw, str):
            hosts = tuple(h.strip() for h in hosts_raw.replace(',', '\n').splitlines() if h.strip())
        elif isinstance(hosts_raw, (list, tuple)):
            hosts = tuple(str(h or '').strip() for h in hosts_raw if str(h or '').strip())
        else:
            hosts = ()
        return cls(
            project_id=str(raw.get('project_id') or '').strip(),
            name=str(raw.get('name') or '').strip(),
            repo_uuid=str(raw.get('repo_uuid') or '').strip(),
            repo_root_url=str(raw.get('repo_root_url') or '').strip(),
            project_path_prefix=str(raw.get('project_path_prefix') or '').strip(),
            directions=directions,
            notes=str(raw.get('notes') or '').strip(),
            approved_model_id=str(raw.get('approved_model_id') or '').strip(),
            approved_model_hosts=hosts,
        )


@dataclass(frozen=True)
class SvnClientInfo:
    """本机 SVN 客户端信息。"""

    binary_path: str
    version: str
    version_tuple: tuple[int, ...]


@dataclass(frozen=True)
class SvnCommandResult:
    """SVN 命令原始执行结果（stdout/stderr 严格分离，不裁剪 stdout 原始字节）。"""

    command: tuple[str, ...]
    returncode: int
    stdout_bytes: bytes
    stderr_bytes: bytes
    stdout_text: str = ''
    stderr_text: str = ''


@dataclass(frozen=True)
class SvnLineageSegment:
    """SVN 分支谱系中的单个连续节点历史段（同一 path + origin_rev 唯一标识一次节点生命周期）。"""

    path: str
    origin_rev: int
    end_rev: int
    copyfrom_path: str = ''
    copyfrom_rev: int | None = None


@dataclass(frozen=True)
class SvnBranchLineage:
    """分支向上追溯的完整谱系结果。"""

    segments: tuple[SvnLineageSegment, ...]
    complete: bool = True


@dataclass(frozen=True)
class SvnTargetInfo:
    """`svn info --xml` 结构化结果。"""

    url: str
    relative_url: str
    repo_root: str
    repo_uuid: str
    revision: int
    last_changed_rev: int
    last_changed_author: str
    last_changed_date: str
    kind: str
    wc_root: str = ''
    wc_depth: str = ''
    wc_schedule: str = ''
    is_working_copy: bool = False


@dataclass(frozen=True)
class SvnChangedPath:
    """单次提交中的一条变更路径记录。"""

    action: str
    path: str
    kind: str = ''
    copyfrom_path: str = ''
    copyfrom_rev: int | None = None
    text_mods: bool | None = None
    prop_mods: bool | None = None


@dataclass(frozen=True)
class SvnLogEntry:
    """单条 SVN 提交日志记录。"""

    revision: int
    author: str
    date: str
    message: str
    changed_paths: tuple[SvnChangedPath, ...]
    source_url: str = ''
    repo_uuid: str = ''
    repo_root: str = ''

    @property
    def first_line_message(self) -> str:
        for line in str(self.message or '').splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return ''

    @property
    def paths_summary(self) -> str:
        count = len(self.changed_paths)
        if count == 0:
            return ''
        first = self.changed_paths[0].path
        if count == 1:
            return first
        return f'{first} (+{count - 1})'


@dataclass(frozen=True)
class SvnStatusEntry:
    """`svn status --xml` 中的单条工作副本/远端状态（保留根目录 `''` 及目录项）。"""

    path: str
    abs_path: str
    wc_item: str
    wc_props: str = 'none'
    wc_revision: int | None = None
    wc_switched: bool = False
    wc_tree_conflicted: bool = False
    wc_copied: bool = False
    moved_from: str = ''
    moved_to: str = ''
    repos_item: str = 'none'
    repos_props: str = 'none'
    repos_rev: int | None = None

    @property
    def has_remote_change(self) -> bool:
        return (self.repos_item not in ('', 'none')) or (self.repos_props not in ('', 'none'))

    @property
    def has_conflict(self) -> bool:
        return (
            self.wc_item == 'conflicted'
            or self.wc_props == 'conflicted'
            or self.wc_tree_conflicted
        )


@dataclass(frozen=True)
class SvnWorkingCopySnapshot:
    """目标工作副本只读健康快照。"""

    wc_path: str
    info: SvnTargetInfo
    entries: tuple[SvnStatusEntry, ...]
    target_revision: int | None = None
    is_wc_root: bool = True
    has_local_changes: bool = False
    has_conflicts: bool = False
    has_unversioned: bool = False
    has_switched: bool = False
    has_externals: bool = False
    has_incomplete: bool = False
    sparse_entries: tuple[str, ...] = ()
    has_mixed_revisions: bool = False
    distinct_revisions: tuple[int, ...] = ()
    remote_behind: bool = False
    remote_changes: tuple[SvnStatusEntry, ...] = ()
    remote_check_performed: bool = False
    remote_check_error: str = ''


@dataclass(frozen=True)
class SvnPropertyValue:
    """SVN 属性值（保留原始字节与文本视图）。"""

    path: str
    name: str
    value_bytes: bytes
    value_text: str


@dataclass(frozen=True)
class ValidationIssue:
    """结构化核验问题。"""

    code: str
    severity: str  # 'block' | 'warning' | 'info'
    message: str
    detail: str = ''
    confirmable: bool = False
    confirmation_id: str = ''
    risk_hunk_id: str = ''
    target_snapshot_sha256: str = ''
    source_diff_fingerprint: str = ''


@dataclass(frozen=True)
class Stage1PreflightReport:
    """Stage 1 只读预检与选版核验报告。"""

    project_id: str
    project_name: str
    direction_id: str
    direction_label: str
    source_url: str
    target_url: str
    target_wc_path: str
    client_info: SvnClientInfo | None = None
    source_info: SvnTargetInfo | None = None
    target_remote_info: SvnTargetInfo | None = None
    target_wc_snapshot: SvnWorkingCopySnapshot | None = None
    selected_revisions: tuple[int, ...] = ()
    verified_revisions: tuple[int, ...] = ()
    execution_batches: tuple[tuple[int, ...], ...] = ()
    issues: tuple[ValidationIssue, ...] = field(default_factory=tuple)

    @property
    def blocking_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == 'block')

    @property
    def warnings(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == 'warning')

    @property
    def infos(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == 'info')

    @property
    def passed(self) -> bool:
        return len(self.blocking_issues) == 0 and len(self.verified_revisions) > 0


# ---------------------------------------------------------------------------
# Stage 2：只读依赖预警、混合提交原始差异块、历史回退核查与严格模型通道数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawDiffHunk:
    """单个 SVN 修订中的一条原始统一差异块（禁止改写或模糊匹配）。"""

    hunk_id: str
    revision: int
    relative_path: str
    hunk_index: int
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    raw_lines: tuple[str, ...]
    context_before: tuple[str, ...]
    removed_lines: tuple[str, ...]
    added_lines: tuple[str, ...]
    context_after: tuple[str, ...]
    fingerprint: str  # 仅作跨机定位线索；日志不保存差异块明文
    is_config_file: bool = False
    file_action: str = 'M'  # 'A' | 'M' | 'D' | 'R'
    old_no_newline: bool = False
    new_no_newline: bool = False


@dataclass(frozen=True)
class DiffFilePatch:
    """单个修订中单个文件的解析差异（含属性变更与二进制标记）。"""

    revision: int
    relative_path: str
    file_action: str = 'M'
    is_binary: bool = False
    is_config_file: bool = False
    has_property_changes: bool = False
    property_names: tuple[str, ...] = ()
    hunks: tuple[RawDiffHunk, ...] = ()
    raw_diff_sha256: str = ''
    parse_error: str = ''


@dataclass(frozen=True)
class HunkTargetMatch:
    """单条原始差异块相对当前目标工作副本的严格精确匹配评估结果。"""

    hunk_id: str
    revision: int
    relative_path: str
    status: str  # 'exact_match_ready' | 'already_present' | 'ambiguous_duplicate_context' | 'context_mismatch' | 'target_file_missing' | 'binary_or_unreadable'
    match_lines: tuple[int, ...] = ()
    already_present_lines: tuple[int, ...] = ()
    reason: str = ''
    can_apply_exact: bool = False


@dataclass(frozen=True)
class ConfigTriageItem:
    """预检阶段需要人工裁决的环境/构建配置差异（已脱敏，绑定目标与源差异快照及逐块变更类型）。"""

    item_id: str
    revision: int
    relative_path: str
    hunk_ids: tuple[str, ...]
    redacted_diff_preview: str
    redacted_secret_count: int = 0
    decision_required: bool = True
    summary: str = ''
    target_snapshot_sha256: str = ''
    source_diff_sha256: str = ''
    hunk_kinds: tuple[tuple[str, str], ...] = ()  # ((hunk_id, 'add_only' | 'modify_or_delete' | 'mixed_env_and_add'), ...)
    hunk_previews: tuple[tuple[str, str], ...] = ()  # ((hunk_id, redacted_preview), ...)

    def kind_of_hunk(self, hunk_id: str) -> str:
        for hid, kind in self.hunk_kinds:
            if hid == hunk_id:
                return kind
        return 'modify_or_delete'

    def add_only_hunk_ids(self) -> tuple[str, ...]:
        return tuple(hid for hid, kind in self.hunk_kinds if kind == 'add_only')


CONFIG_TRIAGE_ACTIONS = frozenset({
    'keep_target',
    'merge_selected_hunks',
    'merge_all',
    'defer',
})


@dataclass(frozen=True)
class ConfigTriageDecision:
    """配置文件的人工裁决结果（强绑定版本、路径、批准差异块与目标快照）。"""

    item_id: str
    revision: int
    relative_path: str
    action: str  # 'keep_target' | 'merge_selected_hunks' | 'merge_all' | 'defer'
    approved_hunk_ids: tuple[str, ...] = ()
    target_snapshot_sha256: str = ''
    source_diff_sha256: str = ''


@dataclass(frozen=True)
class RevisionSplitAssessment:
    """单个修订的混合提交拆分与部分合入可行性评估。"""

    revision: int
    files: tuple[DiffFilePatch, ...]
    hunk_matches: tuple[HunkTargetMatch, ...]
    is_partial: bool = False
    approved_hunk_ids: tuple[str, ...] = ()
    excluded_hunk_ids: tuple[str, ...] = ()
    inseparable_reasons: tuple[str, ...] = ()
    config_items: tuple[ConfigTriageItem, ...] = ()


@dataclass(frozen=True)
class RevisionHistoryFinding:
    """单个已选修订在目标分支上的历史合并与回退核查结果。"""

    revision: int
    status: str  # 'pending' | 'already_in_target' | 'partially_in_target' | 'reverted_confirmed' | 'needs_verification' | 'history_incomplete'
    in_root_mergeinfo: bool = False
    in_subtree_mergeinfo_paths: tuple[str, ...] = ()
    first_merge_rev: int | None = None
    revert_rev: int | None = None
    revert_other_changes: tuple[str, ...] = ()
    subsequent_target_revs: tuple[int, ...] = ()
    present_hunk_ids: tuple[str, ...] = ()
    missing_hunk_ids: tuple[str, ...] = ()
    diverged_hunk_ids: tuple[str, ...] = ()
    requires_remerge_confirmation: bool = False
    summary: str = ''
    evidence: tuple[str, ...] = ()
    reverted_hunk_ids: tuple[str, ...] = ()
    unverifiable_items: tuple[str, ...] = ()
    effective_mergeinfo_summary: str = ''


@dataclass(frozen=True)
class DependencyFinding:
    """前置依赖预警条目（按证据严格分级）。"""

    finding_id: str
    grade: str  # 'definite_missing' | 'suspected' | 'coverage_gap'
    symbol: str
    revision: int
    relative_path: str
    hunk_id: str = ''
    source_provider_rev: int | None = None
    source_provider_hunk_id: str = ''
    provider_path: str = ''
    category: str = ''  # 'unselected_commit' | 'excluded_hunk' | 'config_missing' | 'lombok_generated' | 'spring_injection' | 'mybatis_alias' | 'external_dependency' | 'unresolved_unverified' | 'scan_gap'
    message: str = ''
    evidence: tuple[str, ...] = ()
    requires_human_confirmation: bool = False


@dataclass(frozen=True)
class Stage2CoverageStats:
    """Stage 2 静态与可选 AI 辅助核查的覆盖与缺口统计。"""

    target_files_scanned: int = 0
    target_files_skipped: int = 0
    unselected_revs_inspected: int = 0
    ai_advisory_status: str = 'not_run'  # 'completed' | 'blocked_by_boundary' | 'error' | 'not_run'
    ai_advisory_model: str = ''
    ai_advisory_reason: str = ''
    coverage_gaps: tuple[str, ...] = ()
    can_continue_scan: bool = False
    continuation_summary: str = ''


@dataclass
class Stage2ScanCache:
    """Stage 2 可续扫只读缓存（绑定快照标识与单文件指纹；大仓分批继续扫描时复用已验证进度，异常或过期自动作废）。"""

    cache_key: tuple = ()
    # 目标工作副本分批扫描进度 + 已扫文件指纹（size, mtime_ns, sha256）+ 超大文件专项队列
    wc_candidate_files: list[str] = field(default_factory=list)
    wc_next_index: int = 0
    wc_total_bytes_scanned: int = 0
    wc_complete: bool = False
    wc_file_fingerprints: dict[str, tuple[int, int, str]] = field(default_factory=dict)
    wc_large_files_queue: list[str] = field(default_factory=list)
    wc_large_files_scanned: set[str] = field(default_factory=set)
    target_index: object = None
    # 源分支未选前置提交分批扫描进度（失败版本必须留待重试，绝不标记完成！）
    unselected_next_rev: int | None = None
    unselected_complete: bool = False
    unselected_log_failed: bool = False
    unselected_inspected_revs: set[int] = field(default_factory=set)
    unselected_failed_revs: set[int] = field(default_factory=set)
    unselected_providers: dict = field(default_factory=dict)
    unselected_gaps: dict[str, object] = field(default_factory=dict)
    # 目标分支历史分页与差异缓存
    target_logs_by_rev: dict = field(default_factory=dict)
    target_history_next_rev: int | None = None
    target_history_complete: bool = False
    target_diff_cache: dict = field(default_factory=dict)
    # 源文件内容缓存
    source_context_cache: object = None

    def reset_all(self, new_key: tuple = ()) -> None:
        self.cache_key = new_key
        self.wc_candidate_files.clear()
        self.wc_next_index = 0
        self.wc_total_bytes_scanned = 0
        self.wc_complete = False
        self.wc_file_fingerprints.clear()
        self.wc_large_files_queue.clear()
        self.wc_large_files_scanned.clear()
        self.target_index = None
        self.unselected_next_rev = None
        self.unselected_complete = False
        self.unselected_log_failed = False
        self.unselected_inspected_revs.clear()
        self.unselected_failed_revs.clear()
        self.unselected_providers.clear()
        self.unselected_gaps.clear()
        self.target_logs_by_rev.clear()
        self.target_history_next_rev = None
        self.target_history_complete = False
        self.target_diff_cache.clear()
        self.source_context_cache = None

    def reset_wc_index_only(self) -> None:
        """目标工作副本文件发生变化时，作废全部已扫文件索引与超大文件进度。"""
        self.wc_candidate_files.clear()
        self.wc_next_index = 0
        self.wc_total_bytes_scanned = 0
        self.wc_complete = False
        self.wc_file_fingerprints.clear()
        self.wc_large_files_queue.clear()
        self.wc_large_files_scanned.clear()
        self.target_index = None


@dataclass(frozen=True)
class Stage2AnalysisReport:
    """Stage 2 只读综合核查报告（依赖预警 + 混合拆分 + 历史回退 + 覆盖缺口）。"""

    project_id: str
    direction_id: str
    source_url: str
    target_url: str
    target_wc_path: str
    selected_revisions: tuple[int, ...]
    split_assessments: tuple[RevisionSplitAssessment, ...] = ()
    history_findings: tuple[RevisionHistoryFinding, ...] = ()
    dependency_findings: tuple[DependencyFinding, ...] = ()
    config_items: tuple[ConfigTriageItem, ...] = ()
    ai_advisory_notes: tuple[str, ...] = ()
    coverage: Stage2CoverageStats = field(default_factory=Stage2CoverageStats)
    blocking_issues: tuple[ValidationIssue, ...] = ()
    warnings: tuple[ValidationIssue, ...] = ()
    confirmed_suspected_ids: tuple[str, ...] = ()
    confirmed_logic_risk_ids: tuple[str, ...] = ()
    confirmed_logic_risk_bindings: tuple[tuple[str, str, str, str], ...] = ()
    config_decisions: tuple[ConfigTriageDecision, ...] = ()
    target_wc_revision: int = 0
    target_repo_uuid: str = ''
    source_head_revision: int = 0
    preflight_snapshot_fingerprint: str = ''

    @property
    def definite_missing_dependencies(self) -> tuple[DependencyFinding, ...]:
        return tuple(f for f in self.dependency_findings if f.grade == 'definite_missing')

    @property
    def suspected_dependencies(self) -> tuple[DependencyFinding, ...]:
        return tuple(f for f in self.dependency_findings if f.grade == 'suspected')

    @property
    def dependency_coverage_gaps(self) -> tuple[DependencyFinding, ...]:
        return tuple(f for f in self.dependency_findings if f.grade == 'coverage_gap')

    @property
    def ready_for_execution_plan(self) -> bool:
        status, _reason = self.evaluate_verdict()
        return status == 'passed'

    @property
    def has_coverage_gaps(self) -> bool:
        return bool(
            self.coverage.coverage_gaps
            or self.dependency_coverage_gaps
            or self.coverage.target_files_skipped > 0
            or self.coverage.ai_advisory_status in ('error', 'blocked_by_boundary')
            or any(hf.status == 'history_incomplete' for hf in self.history_findings)
        )

    def unconfirmed_suspected_dependencies(
        self,
        confirmed_ids: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> tuple[DependencyFinding, ...]:
        active_confirmed = (
            set(self.confirmed_suspected_ids)
            if confirmed_ids is None
            else set(confirmed_ids)
        )
        return tuple(
            f for f in self.suspected_dependencies
            if f.finding_id not in active_confirmed
        )

    def evaluate_verdict(
        self,
        confirmed_suspected_ids: set[str] | frozenset[str] | tuple[str, ...] | None = None,
        confirmed_logic_risk_ids: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> tuple[str, str]:
        """严格四态核查结论：
        - 'blocked'：明确缺失必要依赖、扫描截断或其他不可勾选硬阻塞（强制拦截）
        - 'incomplete'：存在影响判断的覆盖缺口（暂停）
        - 'awaiting_confirmation'：存在待人工确认的疑似依赖或可勾选 LOGIC_* 风险（暂停）
        - 'passed'：核查通过（允许进入执行计划阶段）
        """
        if self.definite_missing_dependencies:
            first_dep = self.definite_missing_dependencies[0]
            return 'blocked', first_dep.message
        hard_blocks = self.hard_blocking_issues()
        if hard_blocks:
            return 'blocked', hard_blocks[0].message
        if self.has_coverage_gaps:
            gap_msg = (
                self.coverage.coverage_gaps[0]
                if self.coverage.coverage_gaps
                else (
                    self.dependency_coverage_gaps[0].message
                    if self.dependency_coverage_gaps
                    else (
                        self.coverage.ai_advisory_reason
                        or f'目标工作副本有 {self.coverage.target_files_skipped} 个文件跳过，核查不完整。'
                    )
                )
            )
            return 'incomplete', f'核查不完整（存在覆盖缺口，已暂停）：{gap_msg}'
        pending_logic = self.unconfirmed_logic_risks(confirmed_logic_risk_ids)
        if pending_logic:
            return (
                'awaiting_confirmation',
                f'存在 {len(pending_logic)} 项原有业务逻辑风险等待人工核实勾选（已暂停）：{pending_logic[0].message}',
            )
        pending_suspected = self.unconfirmed_suspected_dependencies(confirmed_suspected_ids)
        if pending_suspected:
            return (
                'awaiting_confirmation',
                f'存在 {len(pending_suspected)} 项疑似依赖等待人工确认（已暂停）：{pending_suspected[0].message}',
            )
        return (
            'passed',
            f'Stage 2 深度核查通过（已核清 {len(self.selected_revisions)} 个版本）',
        )

    @property
    def verdict_status(self) -> str:
        status, _reason = self.evaluate_verdict()
        return status

    def hard_blocking_issues(self) -> tuple[ValidationIssue, ...]:
        """返回不可人工勾选确认的硬阻塞项（含 LOGIC_SCOPE_SCAN_INCOMPLETE）。"""
        return tuple(
            issue for issue in self.blocking_issues
            if not (
                issue.confirmable
                and issue.code in CONFIRMABLE_LOGIC_RISK_CODES
                and bool(issue.confirmation_id)
            )
        )

    def confirmable_logic_risks(self) -> tuple[ValidationIssue, ...]:
        """返回允许绑定指纹后人工勾选确认的 LOGIC_* 风险项。"""
        return tuple(
            issue for issue in self.blocking_issues
            if issue.confirmable
            and issue.code in CONFIRMABLE_LOGIC_RISK_CODES
            and bool(issue.confirmation_id)
        )

    def unconfirmed_logic_risks(
        self,
        confirmed_logic_risk_ids: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> tuple[ValidationIssue, ...]:
        active_confirmed = (
            set(self.confirmed_logic_risk_ids)
            if confirmed_logic_risk_ids is None
            else set(confirmed_logic_risk_ids)
        )
        return tuple(
            issue for issue in self.confirmable_logic_risks()
            if issue.confirmation_id not in active_confirmed
        )


def compute_preflight_snapshot_fingerprint(preflight_report: Stage1PreflightReport) -> str:
    """基于 Stage 1 预检的完整仓库/工作副本基线快照计算不可伪造的输入快照指纹（用于绑定 Stage 2 报告与 Stage 3 建账）。"""
    wc_snap = preflight_report.target_wc_snapshot
    src_info = preflight_report.source_info
    tgt_info = preflight_report.target_remote_info
    raw_wc = str(preflight_report.target_wc_path or '').strip()
    wc_key = os.path.normcase(os.path.realpath(os.path.abspath(raw_wc))) if raw_wc else ''
    payload = {
        'project_id': str(preflight_report.project_id or ''),
        'direction_id': str(preflight_report.direction_id or ''),
        'source_url': str(preflight_report.source_url or '').strip().rstrip('/'),
        'source_repo_uuid': src_info.repo_uuid if src_info is not None else '',
        'source_head_revision': int(src_info.revision) if src_info is not None else 0,
        'target_url': str(preflight_report.target_url or '').strip().rstrip('/'),
        'target_repo_uuid': (
            wc_snap.info.repo_uuid if wc_snap is not None else (tgt_info.repo_uuid if tgt_info is not None else '')
        ),
        'target_wc_key': wc_key,
        'target_wc_revision': int(wc_snap.info.revision) if wc_snap is not None else 0,
        'verified_revisions': [int(r) for r in preflight_report.verified_revisions],
        'execution_batches': [[int(r) for r in b] for b in preflight_report.execution_batches],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()
