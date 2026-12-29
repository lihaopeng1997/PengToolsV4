# -*- coding: utf-8 -*-
"""AI 代码合并 Stage 1 预检、仓库/方向核验与强制选版闸门。

严格只读：本模块仅调用 tools/code_merge/svn_readonly.py，不执行任何写入或 SVN 变更命令。
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable

from tools.code_merge.models import (
    DirectionRule,
    MergeProjectConfig,
    Stage1PreflightReport,
    SvnLogEntry,
    SvnTargetInfo,
    SvnWorkingCopySnapshot,
    ValidationIssue,
)
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    canonical_svn_url,
    find_common_lineage_ancestors,
    get_branch_ancestry_lineage,
    get_client_info,
    get_info,
    get_revision_log_entry,
    get_working_copy_snapshot,
    normalize_repo_rel_path,
    redact_sensitive_text,
    redact_svn_url,
    validate_svn_url,
)

_ROLE_TOKEN_TO_CANONICAL: dict[str, str] = {
    'dev': 'DEV',
    'develop': 'DEV',
    'development': 'DEV',
    'feature': 'DEV',
    'feat': 'DEV',
    'int': 'INT',
    'integration': 'INT',
    'integrate': 'INT',
    'sit': 'SIT',
    'uat': 'UAT',
    'uta': 'UAT',
    'staging': 'UAT',
    'stage': 'UAT',
    'pre': 'PRE',
    'preprod': 'PRE',
    'gray': 'PRE',
    'grey': 'PRE',
    'sim': 'PRE',
    'simulation': 'PRE',
    'release': 'RELEASE',
    'rel': 'RELEASE',
    'rc': 'RELEASE',
    'prod': 'PROD',
    'production': 'PROD',
    'prd': 'PROD',
    'master': 'PROD',
    'main': 'PROD',
    'online': 'PROD',
    'hotfix': 'HOTFIX',
    'hf': 'HOTFIX',
    'trunk': 'TRUNK',
    'tags': 'TAG',
    'tag': 'TAG',
}
_LEADING_ASCII_RE = re.compile(r'^([A-Za-z]+)(?:$|[^A-Za-z])')


def normalize_branch_role(role: str) -> str:
    """将配置中的角色名规范化为统一基线角色标识。"""
    key = str(role or '').strip().lower()
    if not key:
        return 'UNKNOWN'
    return _ROLE_TOKEN_TO_CANONICAL.get(key, key.upper())


def classify_branch_role(
    branch_rel_path: str,
    *,
    project_root: str = '',
    extra_roles: Iterable[str] = (),
) -> str:
    """根据源分支实际分支路径段识别基线角色。

    规则：
    - 先剥离项目根前缀，再定位最末端的 `tags`/`trunk`/`branches` 结构段，仅对实际分支路径段识别，
      避免多级项目目录名（如 `/company/dev-platform/branches/SIT`）误判为 `DEV`；
    - 仅按词边界匹配；若同一分支路径中出现多个冲突基线角色（如 `DEV-SIT` 或 `dev/sit`），返回 `'CONFLICT'`；
    - 无法识别时返回 `'UNKNOWN'`。
    """
    norm_path = normalize_repo_rel_path(branch_rel_path)
    rel_local = norm_path
    if project_root:
        norm_root = normalize_repo_rel_path(project_root)
        if norm_root != '/' and (norm_path == norm_root or norm_path.startswith(norm_root + '/')):
            rel_local = norm_path[len(norm_root):] or '/'

    segments = [seg for seg in rel_local.split('/') if seg]
    if not segments:
        return 'UNKNOWN'

    lower_segments = [seg.lower() for seg in segments]
    if 'tags' in lower_segments or 'tag' in lower_segments:
        return 'TAG'
    if lower_segments[-1] == 'trunk':
        return 'TRUNK'

    # 定位最末端的 branches/branch 容器段，只检查其后的真实分支名称段
    branch_container_idx = -1
    for idx, seg in enumerate(lower_segments):
        if seg in ('branches', 'branch'):
            branch_container_idx = idx
    if branch_container_idx >= 0:
        segments = segments[branch_container_idx + 1:]
        lower_segments = lower_segments[branch_container_idx + 1:]
    if not segments:
        return 'UNKNOWN'

    role_map = dict(_ROLE_TOKEN_TO_CANONICAL)
    for extra in extra_roles:
        token = str(extra or '').strip().lower()
        if token and token not in role_map:
            role_map[token] = token.upper()

    found_roles: set[str] = set()
    for seg in segments:
        parts = [p for p in re.split(r'[-_.\s]+', seg) if p]
        for token in parts:
            low = token.lower()
            if low in role_map:
                found_roles.add(role_map[low])
                continue
            m = _LEADING_ASCII_RE.match(low)
            if m:
                ascii_head = m.group(1).lower()
                if ascii_head in role_map:
                    found_roles.add(role_map[ascii_head])

    if not found_roles:
        return 'UNKNOWN'
    if len(found_roles) > 1:
        return 'CONFLICT'
    return next(iter(found_roles))


def _is_broad_auxiliary_prefix(
    pattern: str,
    *,
    project_root: str = '',
    repo_root: str = '',
) -> bool:
    """判断命中的辅助前缀是否过于宽泛（如项目根、其任意上级目录、`/*` 或 `/branches/*`）。

    统一转换为仓库相对路径后再判定，确保完整 SVN 地址、相对路径与上级目录得到完全一致的安全结论；
    无法将完整地址归约到当前仓库根时，按 fail-closed 视为宽泛（不授予未知角色自定义放行权）。
    """
    pat = str(pattern or '').strip()
    if not pat:
        return True

    if '://' in pat:
        raw_url_head = pat.split('*', 1)[0]
        if not repo_root:
            return True
        try:
            canon_repo = canonical_svn_url(repo_root)
            canon_head = canonical_svn_url(raw_url_head.rstrip('/\\'))
        except ValueError:
            return True
        if canon_head == canon_repo:
            rel_base = '/'
        elif canon_head.startswith(canon_repo + '/'):
            rel_base = canon_head[len(canon_repo):]
        else:
            # 完整 URL 不在当前仓库根下，无法确认范围，fail-closed
            return True
        norm_base = normalize_repo_rel_path(rel_base)
    else:
        raw_base = pat.split('*', 1)[0]
        norm_base = normalize_repo_rel_path(raw_base) if raw_base.strip('/\\') else '/'

    norm_root = normalize_repo_rel_path(project_root) if project_root else '/'
    if norm_base == '/':
        return True
    # 项目根目录本身及其任意上级目录均属于宽泛授权
    if norm_root != '/' and _path_is_within_prefix(norm_root, norm_base):
        return True
    # 必须落在项目根内部（若存在项目根）
    if norm_root != '/' and not _path_is_within_prefix(norm_base, norm_root):
        return True
    base_parts = [p.lower() for p in norm_base.split('/') if p]
    if base_parts and base_parts[-1] in ('branches', 'branch', 'tags', 'tag', 'trunk'):
        return True
    return False


def _path_is_within_prefix(path: str, prefix: str) -> bool:
    norm_path = normalize_repo_rel_path(path)
    norm_prefix = normalize_repo_rel_path(prefix)
    if norm_prefix == '/':
        return True
    return norm_path == norm_prefix or norm_path.startswith(norm_prefix + '/')


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a = normalize_repo_rel_path(path_a)
    b = normalize_repo_rel_path(path_b)
    return _path_is_within_prefix(a, b) or _path_is_within_prefix(b, a)


def infer_project_root_from_target(target_rel_path: str) -> str:
    """根据目标分支相对路径推断同仓库项目根目录（前后台共用，支持多级项目路径）。

    例如：
    - `/proj-a/branches/int` -> `/proj-a`
    - `/company/dev-platform/branches/INT` -> `/company/dev-platform`
    - `/branches/int` -> `/`（单项目仓）
    - `/proj-a/int` -> `/proj-a`
    - `/int` -> `/`
    """
    norm = normalize_repo_rel_path(target_rel_path)
    parts = [part for part in norm.split('/') if part]
    if not parts:
        return '/'
    # 取最末端的结构段（branches/branch/tags/tag/trunk），防止上级目录恰含同名路径段
    marker_idx = -1
    for idx, seg in enumerate(parts):
        if seg.lower() in ('branches', 'branch', 'tags', 'tag', 'trunk'):
            marker_idx = idx
    if marker_idx >= 0:
        return '/' + '/'.join(parts[:marker_idx]) if marker_idx > 0 else '/'
    if len(parts) >= 2:
        return '/' + '/'.join(parts[:-1])
    return '/'


_infer_project_root_from_target = infer_project_root_from_target


def match_source_prefix_pattern(
    source_url: str,
    source_rel_path: str,
    pattern: str,
) -> bool:
    """判断源分支是否命中方向规则中可选的辅助前缀（严格按目录边界匹配）。

    规则：
    - 无通配符 `/proj-a/branches/dev`：仅匹配 `/proj-a/branches/dev` 或其子路径 `/proj-a/branches/dev/...`，不匹配 `/proj-a/branches/dev-other`；
    - 含目录斜杠通配符 `/proj-a/branches/dev/*` 或 `svn://.../dev/*`：保留 `/` 目录边界，仅匹配 `dev/` 下的子分支，绝不误放行同级 `dev-other`；
    - 显式前缀通配符 `/proj-a/branches/dev-*`：按用户明确写出的前缀模式匹配。
    """
    pat = str(pattern or '').strip()
    if not pat:
        return False

    if '://' in pat:
        if '*' in pat:
            head, tail = pat.split('*', 1)
            had_slash = head.endswith('/') or head.endswith('\\')
            try:
                canon_head = canonical_svn_url(head.rstrip('/\\'))
                canon_src = canonical_svn_url(source_url)
            except ValueError:
                return False
            glob_pat = f'{canon_head}/*{tail}' if had_slash else f'{canon_head}*{tail}'
            return fnmatch.fnmatchcase(canon_src, glob_pat)
        try:
            canon_pat = canonical_svn_url(pat)
            canon_src = canonical_svn_url(source_url)
        except ValueError:
            return False
        return canon_src == canon_pat or canon_src.startswith(canon_pat + '/')

    norm_src = normalize_repo_rel_path(source_rel_path)
    if '*' in pat:
        head, tail = pat.split('*', 1)
        had_slash = head.endswith('/') or head.endswith('\\')
        norm_head = normalize_repo_rel_path(head) if head.strip('/\\') else '/'
        if had_slash:
            glob_pat = (norm_head.rstrip('/') + '/*' + tail) if norm_head != '/' else ('/*' + tail)
        else:
            glob_pat = norm_head + '*' + tail
        return fnmatch.fnmatchcase(norm_src, glob_pat)
    return _path_is_within_prefix(norm_src, pat)


def build_execution_batches(sorted_revisions: Iterable[int]) -> tuple[tuple[int, ...], ...]:
    """按已选修订号生成顺序批次预览：仅把严格连续的已选整数版本成组，绝不补入未选间隙。"""
    revs = sorted({int(r) for r in sorted_revisions if int(r) > 0})
    if not revs:
        return ()
    batches: list[tuple[int, ...]] = []
    current: list[int] = [revs[0]]
    for rev in revs[1:]:
        if rev == current[-1] + 1:
            current.append(rev)
        else:
            batches.append(tuple(current))
            current = [rev]
    batches.append(tuple(current))
    return tuple(batches)


def normalize_selected_revisions(raw_revisions: object) -> tuple[tuple[int, ...], list[ValidationIssue]]:
    """后台强制选版基础校验：禁止空列表、字符串拆分、映射等非法结构，按源修订号升序去重。"""
    issues: list[ValidationIssue] = []
    if raw_revisions is None:
        issues.append(ValidationIssue(
            code='NO_REVISION_SELECTED',
            severity='block',
            message='必须手动勾选至少一个有效的 SVN 提交版本，不允许默认合入最新版本或整条分支。',
        ))
        return (), issues

    # 显式拒绝 str/bytes/dict 或非可迭代对象，避免把 "123" 拆成 r1、r2、r3
    if isinstance(raw_revisions, (str, bytes, bytearray, dict)) or not isinstance(raw_revisions, Iterable):
        issues.append(ValidationIssue(
            code='INVALID_REVISION',
            severity='block',
            message='选版参数结构非法：必须传入修订号列表或集合，禁止传入单个字符串、字节串或字典。',
            detail=f'收到类型：{type(raw_revisions).__name__}',
        ))
        return (), issues

    parsed: set[int] = set()
    invalid_items: list[str] = []
    for item in raw_revisions:
        if isinstance(item, bool):
            invalid_items.append(str(item))
            continue
        try:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned.lower().startswith('r') and cleaned[1:].isdigit():
                    cleaned = cleaned[1:]
                val = int(cleaned)
            elif isinstance(item, int):
                val = item
            else:
                invalid_items.append(repr(item))
                continue
        except (ValueError, TypeError):
            invalid_items.append(str(item))
            continue
        if val <= 0:
            invalid_items.append(str(item))
            continue
        parsed.add(val)

    if invalid_items:
        issues.append(ValidationIssue(
            code='INVALID_REVISION',
            severity='block',
            message=f'存在无效的 SVN 修订号：{", ".join(invalid_items[:10])}',
        ))

    if not parsed:
        issues.append(ValidationIssue(
            code='NO_REVISION_SELECTED',
            severity='block',
            message='必须手动勾选至少一个有效的 SVN 提交版本，不允许默认合入最新版本或整条分支。',
        ))
        return (), issues

    return tuple(sorted(parsed)), issues


def _entry_touches_branch(entry: SvnLogEntry, source_rel_path: str) -> bool:
    """严格判定单条提交是否确实改动了当前源分支；无变更路径证据时默认拦截（fail-closed）。"""
    if not entry.changed_paths:
        return False
    norm_branch = normalize_repo_rel_path(source_rel_path)
    for item in entry.changed_paths:
        if _path_is_within_prefix(item.path, norm_branch):
            return True
    return False


def run_stage1_preflight(
    *,
    project: MergeProjectConfig | None,
    direction_id: str,
    source_url: str,
    selected_revisions: object,
    cached_log_entries: dict[int, SvnLogEntry] | None = None,
    check_remote: bool = True,
    stop_on_copy: bool = True,
    cancel_token: SvnCancelToken | None = None,
) -> Stage1PreflightReport:
    """执行 Stage 1 只读预检：项目/方向边界、分支历史谱系、目标工作副本完整性与逐版实时归属核验。

    注：`cached_log_entries` 仅作可选比对提示，绝不替代实时 SVN 历史归属核验。
    """
    _ = cached_log_entries  # 明确不信任前端缓存跳过实时归属校验
    issues: list[ValidationIssue] = []

    project_id = project.project_id if project is not None else ''
    project_name = project.name if project is not None else ''
    rule: DirectionRule | None = project.get_direction(direction_id) if project is not None else None
    direction_label = rule.label if rule is not None else ''
    target_url = rule.target_svn_url if rule is not None else ''
    target_wc_path = rule.target_wc_path if rule is not None else ''

    # 1. 基础项目与方向检查
    if project is None:
        issues.append(ValidationIssue(
            code='NO_PROJECT_SELECTED',
            severity='block',
            message='请先选择已配置的项目。',
        ))
    elif rule is None:
        issues.append(ValidationIssue(
            code='DIRECTION_NOT_ALLOWED',
            severity='block',
            message=f'项目「{project.name}」未配置方向规则「{direction_id or "（空）"}」。',
        ))
    elif not rule.enabled:
        issues.append(ValidationIssue(
            code='DIRECTION_NOT_ALLOWED',
            severity='block',
            message=f'项目「{project.name}」已禁用方向「{rule.label}」，不允许执行合并。',
        ))

    # 2. 选版基础校验（先检出空选/非法类型或修订号，保证无选版永远被拦截）
    normalized_revs, sel_issues = normalize_selected_revisions(selected_revisions)
    issues.extend(sel_issues)

    # 3. 源地址基础语法与凭据隔离校验
    clean_source_url = ''
    raw_source = str(source_url or '').strip()
    safe_raw_source = redact_svn_url(raw_source)
    if not raw_source:
        issues.append(ValidationIssue(
            code='EMPTY_SOURCE_URL',
            severity='block',
            message='请粘贴完整的源分支 SVN 地址。',
        ))
    else:
        try:
            clean_source_url = validate_svn_url(raw_source)
        except ValueError as exc:
            issues.append(ValidationIssue(
                code='INVALID_SOURCE_URL',
                severity='block',
                message=str(exc),
            ))

    # 4. 本机 SVN 客户端检查
    client_info = None
    try:
        client_info = get_client_info()
    except CodeMergeSvnError as exc:
        issues.append(ValidationIssue(
            code='SVN_CLIENT_UNAVAILABLE',
            severity='block',
            message=str(exc),
        ))
        return Stage1PreflightReport(
            project_id=project_id,
            project_name=project_name,
            direction_id=direction_id,
            direction_label=direction_label,
            source_url=clean_source_url or safe_raw_source,
            target_url=redact_svn_url(target_url),
            target_wc_path=target_wc_path,
            client_info=None,
            selected_revisions=normalized_revs,
            verified_revisions=(),
            execution_batches=build_execution_batches(normalized_revs),
            issues=tuple(issues),
        )

    # 5. 只读读取源分支信息
    source_info: SvnTargetInfo | None = None
    if clean_source_url:
        try:
            source_info = get_info(clean_source_url, cancel_token=cancel_token)
            if source_info.kind and source_info.kind != 'dir':
                issues.append(ValidationIssue(
                    code='SOURCE_NOT_DIRECTORY',
                    severity='block',
                    message=f'源地址必须指向分支目录，当前类型为 `{source_info.kind}`。',
                    detail=redact_svn_url(source_info.url),
                ))
        except CodeMergeSvnError as exc:
            issues.append(ValidationIssue(
                code='SOURCE_UNREACHABLE',
                severity='block',
                message=f'无法读取源分支信息：{redact_sensitive_text(str(exc))}',
                detail=redact_sensitive_text(exc.stderr_text),
            ))

    # 6. 只读读取目标远程地址与目标本地工作副本快照（含递归稀疏/排除项核验）
    target_remote_info: SvnTargetInfo | None = None
    target_wc_snapshot: SvnWorkingCopySnapshot | None = None
    if rule is not None and rule.enabled:
        try:
            target_remote_info = get_info(rule.target_svn_url, cancel_token=cancel_token)
        except CodeMergeSvnError as exc:
            issues.append(ValidationIssue(
                code='TARGET_URL_UNREACHABLE',
                severity='block',
                message=f'无法读取配置的目标 SVN 地址：{redact_sensitive_text(str(exc))}',
                detail=redact_sensitive_text(exc.stderr_text),
            ))

        try:
            target_wc_snapshot = get_working_copy_snapshot(
                rule.target_wc_path,
                check_remote=check_remote,
                cancel_token=cancel_token,
            )
        except CodeMergeSvnError as exc:
            issues.append(ValidationIssue(
                code='TARGET_WC_INVALID',
                severity='block',
                message=f'目标工作副本不可用：{redact_sensitive_text(str(exc))}',
                detail=redact_sensitive_text(exc.stderr_text),
            ))

    # 7. 仓库 UUID、目标工作副本完整性、源目标去重、项目归属、分支谱系与方向限制核验
    if project is not None and rule is not None and rule.enabled:
        expected_uuid = project.repo_uuid.strip()
        if not expected_uuid and target_remote_info is not None:
            expected_uuid = target_remote_info.repo_uuid.strip()

        if target_remote_info is not None and project.repo_uuid and target_remote_info.repo_uuid != project.repo_uuid:
            issues.append(ValidationIssue(
                code='REPO_UUID_MISMATCH',
                severity='block',
                message='目标 SVN 地址的仓库标识（UUID）与项目配置不一致。',
                detail=f'项目={project.repo_uuid}，目标={target_remote_info.repo_uuid}',
            ))

        if target_wc_snapshot is not None:
            wc_info = target_wc_snapshot.info
            if expected_uuid and wc_info.repo_uuid != expected_uuid:
                issues.append(ValidationIssue(
                    code='WC_REPO_UUID_MISMATCH',
                    severity='block',
                    message='目标工作副本属于不同 SVN 仓库（UUID 不一致），禁止使用。',
                    detail=f'期望={expected_uuid}，工作副本={wc_info.repo_uuid}',
                ))
            try:
                if canonical_svn_url(wc_info.url) != canonical_svn_url(rule.target_svn_url):
                    issues.append(ValidationIssue(
                        code='WC_URL_MISMATCH',
                        severity='block',
                        message='目标工作副本指向的 SVN 地址与项目配置的目标分支不一致。',
                        detail=f'配置目标={redact_svn_url(rule.target_svn_url)}，工作副本实际={redact_svn_url(wc_info.url)}',
                    ))
            except ValueError:
                issues.append(ValidationIssue(
                    code='WC_URL_MISMATCH',
                    severity='block',
                    message='无法核实目标工作副本与目标分支地址的一致性。',
                ))

            if not target_wc_snapshot.is_wc_root:
                issues.append(ValidationIssue(
                    code='WC_NOT_ROOT',
                    severity='block',
                    message='目标本地目录不是完整的工作副本根目录，无法核实目录属性与全量范围。',
                    detail=f'配置目录={target_wc_snapshot.wc_path}，实际根目录={wc_info.wc_root}',
                ))
            if target_wc_snapshot.has_conflicts:
                issues.append(ValidationIssue(
                    code='WC_CONFLICTED',
                    severity='block',
                    message='目标工作副本存在未解决的 SVN 冲突，请先处理并恢复干净状态。',
                ))
            if target_wc_snapshot.has_switched:
                issues.append(ValidationIssue(
                    code='WC_SWITCHED',
                    severity='block',
                    message='目标工作副本包含 switched 子目录或文件，范围无法核实，已拦截。',
                ))
            if target_wc_snapshot.has_incomplete:
                sparse_detail = '；'.join(target_wc_snapshot.sparse_entries[:10])
                detail = sparse_detail or f'depth={wc_info.wc_depth or "unknown"}'
                issues.append(ValidationIssue(
                    code='WC_INCOMPLETE',
                    severity='block',
                    message='目标工作副本存在稀疏检出、排除项或不完整目录，无法核实完整代码范围，已拦截。',
                    detail=detail,
                ))
            if target_wc_snapshot.has_externals:
                issues.append(ValidationIssue(
                    code='WC_EXTERNALS',
                    severity='block',
                    message='目标工作副本包含 SVN externals 外部引用，范围无法核实，已拦截。',
                ))
            if target_wc_snapshot.has_mixed_revisions:
                revs_text = ', '.join(f'r{r}' for r in target_wc_snapshot.distinct_revisions[:8])
                issues.append(ValidationIssue(
                    code='WC_MIXED_REVISION',
                    severity='block',
                    message='目标工作副本处于混合修订号状态，请先确认更新至统一版本。',
                    detail=f'当前版本分布：{revs_text}',
                ))
            if target_wc_snapshot.has_local_changes:
                dirty_paths = [
                    (e.path or '<工作副本根目录>')
                    for e in target_wc_snapshot.entries
                    if e.wc_item not in ('normal', 'none', 'unversioned', 'ignored')
                    or e.wc_props in ('modified', 'conflicted')
                ]
                issues.append(ValidationIssue(
                    code='WC_DIRTY',
                    severity='block',
                    message='目标工作副本存在未提交的本地改动或属性修改，合并前必须保持干净。',
                    detail='；'.join(dirty_paths[:10]),
                ))
            if target_wc_snapshot.has_unversioned:
                unv_paths = [e.path for e in target_wc_snapshot.entries if e.wc_item == 'unversioned']
                issues.append(ValidationIssue(
                    code='WC_UNVERSIONED',
                    severity='warning',
                    message=f'目标工作副本存在 {len(unv_paths)} 个未跟踪文件（程序绝不会自动清理；写入前将核查路径是否重叠）。',
                    detail='；'.join(unv_paths[:10]),
                ))
            if check_remote:
                if not target_wc_snapshot.remote_check_performed:
                    issues.append(ValidationIssue(
                        code='REMOTE_CHECK_FAILED',
                        severity='block',
                        message='目标工作副本远端同步状态查询失败，不能判为已同步，已停止。',
                        detail=target_wc_snapshot.remote_check_error,
                    ))
                elif target_wc_snapshot.remote_behind:
                    changed_desc = []
                    for item in target_wc_snapshot.remote_changes[:10]:
                        label = item.path or '<工作副本根目录>'
                        parts = []
                        if item.repos_item not in ('', 'none'):
                            parts.append(f'内容:{item.repos_item}')
                        if item.repos_props not in ('', 'none'):
                            parts.append(f'属性:{item.repos_props}')
                        changed_desc.append(f'{label}({",".join(parts)})')
                    rev_hint = f' r{target_wc_snapshot.target_revision}' if target_wc_snapshot.target_revision else ''
                    issues.append(ValidationIssue(
                        code='TARGET_REMOTE_BEHIND',
                        severity='block',
                        message=f'目标分支远端有新提交（至{rev_hint or "最新"}），需经用户确认更新并重新预检后再合并。',
                        detail='；'.join(changed_desc),
                    ))

        # 源分支与目标分支、项目归属、SVN 共同历史谱系与许可方向核验
        if source_info is not None:
            same_repo = not expected_uuid or source_info.repo_uuid == expected_uuid
            if not same_repo:
                issues.append(ValidationIssue(
                    code='REPO_UUID_MISMATCH',
                    severity='block',
                    message='源分支与目标不属于同一个 SVN 仓库（UUID 不一致），禁止跨仓库合并。',
                    detail=f'源={source_info.repo_uuid}，目标={expected_uuid}',
                ))

            source_rel = normalize_repo_rel_path(source_info.relative_url)
            target_rel = normalize_repo_rel_path(target_remote_info.relative_url) if target_remote_info else ''
            same_or_overlap = False

            try:
                if canonical_svn_url(source_info.url) == canonical_svn_url(rule.target_svn_url):
                    same_or_overlap = True
                    issues.append(ValidationIssue(
                        code='SOURCE_EQUALS_TARGET',
                        severity='block',
                        message='源分支地址与目标分支地址相同，禁止自合并。',
                        detail=redact_svn_url(source_info.url),
                    ))
                elif target_rel and _paths_overlap(source_rel, target_rel):
                    same_or_overlap = True
                    issues.append(ValidationIssue(
                        code='SOURCE_TARGET_OVERLAP',
                        severity='block',
                        message='源分支路径与目标分支路径存在父子包含关系，禁止合并。',
                        detail=f'源={source_rel}，目标={target_rel}',
                    ))
            except ValueError:
                pass

            # 项目归属边界：优先用显式配置的项目路径前缀；未配置时根据目标分支相对路径自动推断同仓项目根
            inferred_target_root = infer_project_root_from_target(target_rel) if target_rel else '/'
            effective_proj_prefix = project.project_path_prefix
            inferred_prefix = False
            if not effective_proj_prefix and inferred_target_root != '/':
                effective_proj_prefix = inferred_target_root
                inferred_prefix = True

            # 角色识别时优先使用更精确的目标项目根，避免上级目录（如 /company/dev-platform）被当成分支角色
            role_project_root = effective_proj_prefix
            if (
                inferred_target_root != '/'
                and (not role_project_root or _path_is_within_prefix(inferred_target_root, role_project_root))
            ):
                role_project_root = inferred_target_root

            if effective_proj_prefix:
                if not _path_is_within_prefix(source_rel, effective_proj_prefix):
                    origin_hint = '（由目标工作副本路径自动推断）' if inferred_prefix else ''
                    issues.append(ValidationIssue(
                        code='PROJECT_OWNERSHIP_MISMATCH',
                        severity='block',
                        message=f'源分支不属于项目「{project.name}」（项目路径边界 `{effective_proj_prefix}`{origin_hint}），已拦截。',
                        detail=f'源相对路径={source_rel}',
                    ))
                if target_rel and not _path_is_within_prefix(target_rel, effective_proj_prefix):
                    issues.append(ValidationIssue(
                        code='PROJECT_OWNERSHIP_MISMATCH',
                        severity='block',
                        message=f'目标分支不属于项目「{project.name}」（要求路径边界 `{effective_proj_prefix}`），请核对项目配置。',
                        detail=f'目标相对路径={target_rel}',
                    ))

            # SVN 连续节点历史谱系核实：按 (path, origin_rev) 校验，杜绝删除同址重建导致的同名路径误判
            if same_repo and not same_or_overlap and target_remote_info is not None and source_info.repo_root:
                try:
                    source_lineage = get_branch_ancestry_lineage(
                        source_info.url,
                        repo_root=source_info.repo_root,
                        peg_revision=source_info.revision,
                        cancel_token=cancel_token,
                    )
                    target_lineage = get_branch_ancestry_lineage(
                        target_remote_info.url,
                        repo_root=target_remote_info.repo_root or source_info.repo_root,
                        peg_revision=target_remote_info.revision,
                        cancel_token=cancel_token,
                    )
                    common_ancestors = find_common_lineage_ancestors(source_lineage, target_lineage)
                    if not common_ancestors:
                        src_desc = ' -> '.join(
                            f'{s.path}@r{s.origin_rev}..r{s.end_rev}' for s in source_lineage.segments
                        )
                        dst_desc = ' -> '.join(
                            f'{s.path}@r{s.origin_rev}..r{s.end_rev}' for s in target_lineage.segments
                        )
                        trunc_hint = ''
                        if not source_lineage.complete or not target_lineage.complete:
                            trunc_hint = '（谱系追溯达到跳数上限，未能确认连续祖先）'
                        issues.append(ValidationIssue(
                            code='SOURCE_ANCESTRY_UNVERIFIED',
                            severity='block',
                            message=f'源分支与目标分支缺少可核实的连续 SVN 共同祖先历史{trunc_hint}，无法确认来源归属，已拦截。',
                            detail=f'源谱系={src_desc}；目标谱系={dst_desc}',
                        ))
                except CodeMergeSvnError as exc:
                    issues.append(ValidationIssue(
                        code='SOURCE_ANCESTRY_UNVERIFIED',
                        severity='block',
                        message=f'无法核实源分支与目标分支的 SVN 连续节点历史：{redact_sensitive_text(str(exc))}',
                        detail=redact_sensitive_text(exc.stderr_text),
                    ))

            # 禁止把同项目其他方向的目标分支当作不匹配的源分支（防反向或越级错合）
            for other_rule in project.directions:
                if other_rule.rule_id == rule.rule_id:
                    continue
                if other_rule.target_role.casefold() == rule.source_role.casefold():
                    continue
                try:
                    if canonical_svn_url(source_info.url) == canonical_svn_url(other_rule.target_svn_url):
                        issues.append(ValidationIssue(
                            code='DIRECTION_NOT_ALLOWED',
                            severity='block',
                            message=f'源分支命中该项目其他受保护目标（{other_rule.target_role}），不符合方向「{rule.label}」，已拦截。',
                            detail=f'源={source_rel}',
                        ))
                        break
                except ValueError:
                    continue

            # 合并方向与基线角色双重校验：
            # 1. 辅助源分支前缀只能收紧范围，绝不能跳过基线角色检查；
            # 2. 明确属于其他基线（SIT/RELEASE/PROD/trunk/tags 等）或角色冲突一律拦截；
            # 3. 仅当角色无法识别（UNKNOWN）且命中“限定范围”的辅助前缀时，允许自定义开发分支通过。
            matched_prefixes: list[str] = []
            if rule.source_url_prefixes:
                matched_prefixes = [
                    pat for pat in rule.source_url_prefixes
                    if match_source_prefix_pattern(source_info.url, source_rel, pat)
                ]
                if not matched_prefixes:
                    issues.append(ValidationIssue(
                        code='DIRECTION_NOT_ALLOWED',
                        severity='block',
                        message=f'源分支不符合项目「{project.name}」在方向「{rule.label}」配置的辅助前缀限制，已拦截。',
                        detail=f'源={source_rel}，允许前缀={", ".join(rule.source_url_prefixes)}',
                    ))

            expected_role = normalize_branch_role(rule.source_role)
            extra_roles = tuple(
                r for d in project.directions for r in (d.source_role, d.target_role) if r
            )
            detected_role = classify_branch_role(
                source_rel,
                project_root=role_project_root,
                extra_roles=extra_roles,
            )
            if detected_role == 'CONFLICT':
                issues.append(ValidationIssue(
                    code='SOURCE_ROLE_UNVERIFIED',
                    severity='block',
                    message=(
                        f'源分支路径包含冲突的基线角色标识（当前方向「{rule.label}」要求 `{expected_role}`），'
                        '已暂停核实，禁止自动放行。'
                    ),
                    detail=f'源={source_rel}',
                ))
            elif detected_role == 'UNKNOWN':
                has_scoped_auth = any(
                    not _is_broad_auxiliary_prefix(
                        pat,
                        project_root=role_project_root,
                        repo_root=source_info.repo_root,
                    )
                    for pat in matched_prefixes
                )
                if not has_scoped_auth:
                    hint = (
                        '命中的辅助前缀范围过宽，请在项目配置中授权更具体的自定义开发分支前缀。'
                        if matched_prefixes else
                        '若确属合法自定义开发分支，请在项目配置的可选源分支前缀中显式授权限定范围。'
                    )
                    issues.append(ValidationIssue(
                        code='SOURCE_ROLE_UNVERIFIED',
                        severity='block',
                        message=(
                            f'无法从源分支路径识别其基线角色（当前方向「{rule.label}」要求 `{expected_role}`），'
                            f'已暂停核实；{hint}'
                        ),
                        detail=f'源={source_rel}',
                    ))
            elif detected_role != expected_role:
                issues.append(ValidationIssue(
                    code='DIRECTION_NOT_ALLOWED',
                    severity='block',
                    message=(
                        f'源分支识别为 `{detected_role}` 基线，不符合项目「{project.name}」'
                        f'许可方向「{rule.label}」（仅允许 `{expected_role}`），已拦截。'
                    ),
                    detail=f'源={source_rel}，识别角色={detected_role}，期望角色={expected_role}',
                ))

    # 8. 逐版实时向 SVN 核实每个已选修订号确实属于当前源分支当前谱系（禁止用缓存跳过）
    verified_revs: list[int] = []
    if source_info is not None and normalized_revs:
        source_rel = normalize_repo_rel_path(source_info.relative_url)
        missing_revs: list[int] = []
        for rev in normalized_revs:
            try:
                entry = get_revision_log_entry(
                    source_info.url,
                    rev,
                    stop_on_copy=stop_on_copy,
                    peg_revision=source_info.revision,
                    cancel_token=cancel_token,
                )
            except CodeMergeSvnError as exc:
                issues.append(ValidationIssue(
                    code='REVISION_VERIFY_FAILED',
                    severity='block',
                    message=f'核验修订号 r{rev} 归属失败：{redact_sensitive_text(str(exc))}',
                    detail=redact_sensitive_text(exc.stderr_text),
                ))
                continue

            if entry is None or not _entry_touches_branch(entry, source_rel):
                missing_revs.append(rev)
            else:
                verified_revs.append(rev)

        if missing_revs:
            missing_text = '、'.join(f'r{r}' for r in missing_revs)
            issues.append(ValidationIssue(
                code='REVISION_NOT_IN_SOURCE_HISTORY',
                severity='block',
                message=f'以下修订号不属于当前源分支当前谱系或缺少有效路径证据，已拒绝：{missing_text}',
                detail=f'源分支={source_rel}@r{source_info.revision}',
            ))

    verified_tuple = tuple(sorted(verified_revs))
    return Stage1PreflightReport(
        project_id=project_id,
        project_name=project_name,
        direction_id=direction_id,
        direction_label=direction_label,
        source_url=redact_svn_url(source_info.url) if source_info is not None else (clean_source_url or safe_raw_source),
        target_url=redact_svn_url(target_url),
        target_wc_path=target_wc_path,
        client_info=client_info,
        source_info=source_info,
        target_remote_info=target_remote_info,
        target_wc_snapshot=target_wc_snapshot,
        selected_revisions=normalized_revs,
        verified_revisions=verified_tuple,
        execution_batches=build_execution_batches(verified_tuple or normalized_revs),
        issues=tuple(issues),
    )


_AUTO_ENV_TIERS: dict[str, int] = {
    'DEV': 10,
    'INT': 20,
    'SIT': 30,
    'UAT': 40,
    'PRE': 50,
    'RELEASE': 60,
    'PROD': 100,
    'TAG': 110,
}


def parse_revision_text(raw_text: str) -> tuple[tuple[int, ...], list[str]]:
    """解析手动输入的逗号/空白分隔 SVN 修订号（禁止隐式展开如 `103-105` 的区间范围）。"""
    text = str(raw_text or '').strip()
    if not text:
        return (), []
    tokens = [tok.strip() for tok in re.split(r'[,，;；\s]+', text) if tok.strip()]
    revs: set[int] = set()
    invalid: list[str] = []
    for tok in tokens:
        cleaned = tok[1:] if (tok.lower().startswith('r') and len(tok) > 1) else tok
        if cleaned.isascii() and cleaned.isdigit():
            val = int(cleaned)
            if val > 0:
                revs.add(val)
            else:
                invalid.append(tok)
        else:
            invalid.append(tok)
    return tuple(sorted(revs)), invalid


def assess_auto_merge_direction(
    source_rel_path: str,
    target_rel_path: str,
    *,
    project_root: str = '',
) -> tuple[str, str, str, str]:
    """零配置自动合并方向防错判定。

    返回 `(status, source_role, target_role, message)`，其中 `status` ∈ `{'allowed', 'needs_confirmation', 'blocked'}`：
    - 目标指向 `TAG` 或 `PROD`：直接拦截；
    - 明显反向合并（如 `INT/SIT/UAT/UTA/PRE/RELEASE/PROD/TAG -> DEV` 或高环境向低环境合并）：直接拦截；
    - `DEV/INT/SIT/UAT/UTA/PRE` 顺向合入测试/预发/发布分支：自动放行；
    - 名称特殊无法识别、角色冲突、同级分支或 `TRUNK`/`HOTFIX`：返回 `needs_confirmation` 由用户确认实际源/目标地址，绝不要求重建项目配置。
    """
    src_role = classify_branch_role(source_rel_path, project_root=project_root)
    dst_role = classify_branch_role(target_rel_path, project_root=project_root)

    if dst_role == 'TAG':
        return 'blocked', src_role, dst_role, '目标工作副本指向 tags 标签目录，禁止合入标签。'
    if dst_role == 'PROD':
        return 'blocked', src_role, dst_role, '目标工作副本识别为生产分支（PROD），禁止通过本工具直接合入生产环境。'
    if src_role in ('PROD', 'TAG') and dst_role != 'TAG':
        return (
            'blocked',
            src_role,
            dst_role,
            f'检测到明显的反向或生产来源合并（{src_role} → {dst_role}），已直接拦截。',
        )

    src_tier = _AUTO_ENV_TIERS.get(src_role)
    dst_tier = _AUTO_ENV_TIERS.get(dst_role)
    if src_tier is not None and dst_tier is not None:
        if src_tier > dst_tier:
            return (
                'blocked',
                src_role,
                dst_role,
                f'检测到明显的反向合并（{src_role} → {dst_role}），已直接拦截以保护低环境分支。',
            )
        if src_tier == dst_tier:
            return (
                'needs_confirmation',
                src_role,
                dst_role,
                f'源分支与目标分支均为 {src_role} 级别，请核对实际源地址与目标地址后确认是否继续。',
            )
        return 'allowed', src_role, dst_role, f'自动识别为顺向合并（{src_role} → {dst_role}）。'

    return (
        'needs_confirmation',
        src_role,
        dst_role,
        f'分支名称较特殊（识别结果：{src_role} → {dst_role}），请核对下方实际源地址与目标地址后确认继续，无需配置项目。',
    )


def run_zero_config_preflight(
    *,
    target_wc_path: str,
    source_url: str,
    selected_revisions: object,
    confirmed_direction_pair: tuple[str, str] | None = None,
    check_remote: bool = True,
    stop_on_copy: bool = True,
    cancel_token: SvnCancelToken | None = None,
) -> Stage1PreflightReport:
    """简化版零配置只读预检：仅需本地目标目录、源分支地址与手动选版，自动识别仓库/地址/方向并保留完整安全核验。"""
    issues: list[ValidationIssue] = []
    clean_wc_path = str(target_wc_path or '').strip()

    normalized_revs, sel_issues = normalize_selected_revisions(selected_revisions)
    issues.extend(sel_issues)

    clean_source_url = ''
    raw_source = str(source_url or '').strip()
    safe_raw_source = redact_svn_url(raw_source)
    if not raw_source:
        issues.append(ValidationIssue(
            code='EMPTY_SOURCE_URL',
            severity='block',
            message='请粘贴开发分支的完整 SVN 地址。',
        ))
    else:
        try:
            clean_source_url = validate_svn_url(raw_source)
        except ValueError as exc:
            issues.append(ValidationIssue(
                code='INVALID_SOURCE_URL',
                severity='block',
                message=str(exc),
            ))

    if not clean_wc_path:
        issues.append(ValidationIssue(
            code='EMPTY_TARGET_WC',
            severity='block',
            message='请先选择本地目标测试分支目录（如 SIT / INT / UAT / UTA）。',
        ))

    client_info = None
    try:
        client_info = get_client_info()
    except CodeMergeSvnError as exc:
        issues.append(ValidationIssue(
            code='SVN_CLIENT_UNAVAILABLE',
            severity='block',
            message=str(exc),
        ))
        return Stage1PreflightReport(
            project_id='',
            project_name='',
            direction_id='',
            direction_label='',
            source_url=clean_source_url or safe_raw_source,
            target_url='',
            target_wc_path=clean_wc_path,
            client_info=None,
            selected_revisions=normalized_revs,
            verified_revisions=(),
            execution_batches=build_execution_batches(normalized_revs),
            issues=tuple(issues),
        )

    target_wc_snapshot: SvnWorkingCopySnapshot | None = None
    target_remote_info: SvnTargetInfo | None = None
    target_url = ''
    expected_uuid = ''
    if clean_wc_path:
        try:
            target_wc_snapshot = get_working_copy_snapshot(
                clean_wc_path,
                check_remote=check_remote,
                cancel_token=cancel_token,
            )
            target_url = target_wc_snapshot.info.url
            expected_uuid = target_wc_snapshot.info.repo_uuid.strip()
        except CodeMergeSvnError as exc:
            issues.append(ValidationIssue(
                code='TARGET_WC_INVALID',
                severity='block',
                message=f'本地目标目录不是可用的 SVN 工作副本：{redact_sensitive_text(str(exc))}',
                detail=redact_sensitive_text(exc.stderr_text),
            ))

    if target_url:
        try:
            target_remote_info = get_info(target_url, cancel_token=cancel_token)
            if not expected_uuid:
                expected_uuid = target_remote_info.repo_uuid.strip()
        except CodeMergeSvnError as exc:
            issues.append(ValidationIssue(
                code='TARGET_URL_UNREACHABLE',
                severity='block',
                message=f'无法读取目标分支远端信息：{redact_sensitive_text(str(exc))}',
                detail=redact_sensitive_text(exc.stderr_text),
            ))

    source_info: SvnTargetInfo | None = None
    if clean_source_url:
        try:
            source_info = get_info(clean_source_url, cancel_token=cancel_token)
            if source_info.kind and source_info.kind != 'dir':
                issues.append(ValidationIssue(
                    code='SOURCE_NOT_DIRECTORY',
                    severity='block',
                    message=f'开发分支地址必须指向分支目录，当前类型为 `{source_info.kind}`。',
                    detail=redact_svn_url(source_info.url),
                ))
        except CodeMergeSvnError as exc:
            issues.append(ValidationIssue(
                code='SOURCE_UNREACHABLE',
                severity='block',
                message=f'无法读取开发分支信息：{redact_sensitive_text(str(exc))}',
                detail=redact_sensitive_text(exc.stderr_text),
            ))

    if target_wc_snapshot is not None:
        wc_info = target_wc_snapshot.info
        if not target_wc_snapshot.is_wc_root:
            issues.append(ValidationIssue(
                code='WC_NOT_ROOT',
                severity='block',
                message='所选本地目录不是完整的工作副本根目录，请选择检出的分支根目录。',
                detail=f'所选={target_wc_snapshot.wc_path}，实际根目录={wc_info.wc_root}',
            ))
        if target_wc_snapshot.has_conflicts:
            issues.append(ValidationIssue(
                code='WC_CONFLICTED',
                severity='block',
                message='目标目录存在未解决的 SVN 冲突，已停止以保护现有代码。',
            ))
        if target_wc_snapshot.has_switched:
            issues.append(ValidationIssue(
                code='WC_SWITCHED',
                severity='block',
                message='目标目录包含 switched 子目录或文件，范围无法核实，已拦截。',
            ))
        if target_wc_snapshot.has_incomplete:
            sparse_detail = '；'.join(target_wc_snapshot.sparse_entries[:10])
            issues.append(ValidationIssue(
                code='WC_INCOMPLETE',
                severity='block',
                message='目标目录存在稀疏检出或不完整目录，无法核实完整范围，已拦截。',
                detail=sparse_detail or f'depth={wc_info.wc_depth or "unknown"}',
            ))
        if target_wc_snapshot.has_externals:
            issues.append(ValidationIssue(
                code='WC_EXTERNALS',
                severity='block',
                message='目标目录包含 SVN externals 外部引用，范围无法核实，已拦截。',
            ))
        if target_wc_snapshot.has_mixed_revisions:
            revs_text = ', '.join(f'r{r}' for r in target_wc_snapshot.distinct_revisions[:8])
            issues.append(ValidationIssue(
                code='WC_MIXED_REVISION',
                severity='block',
                message='目标目录处于混合修订号状态，请先确认更新至统一版本。',
                detail=f'当前版本分布：{revs_text}',
            ))
        if target_wc_snapshot.has_local_changes:
            dirty_paths = [
                (e.path or '<工作副本根目录>')
                for e in target_wc_snapshot.entries
                if e.wc_item not in ('normal', 'none', 'unversioned', 'ignored')
                or e.wc_props in ('modified', 'conflicted')
            ]
            issues.append(ValidationIssue(
                code='WC_DIRTY',
                severity='block',
                message='本地目标目录存在未提交修改，已停止以保护现有代码。',
                detail='；'.join(dirty_paths[:10]),
            ))
        if target_wc_snapshot.has_unversioned:
            unv_paths = [e.path for e in target_wc_snapshot.entries if e.wc_item == 'unversioned']
            issues.append(ValidationIssue(
                code='WC_UNVERSIONED',
                severity='warning',
                message=f'目标目录存在 {len(unv_paths)} 个未跟踪文件（工具绝不会自动清理）。',
                detail='；'.join(unv_paths[:10]),
            ))
        if check_remote:
            if not target_wc_snapshot.remote_check_performed:
                issues.append(ValidationIssue(
                    code='REMOTE_CHECK_FAILED',
                    severity='block',
                    message='远端同步状态查询失败，不能判为已同步，已停止。',
                    detail=target_wc_snapshot.remote_check_error,
                ))
            elif target_wc_snapshot.remote_behind:
                rev_hint = f' r{target_wc_snapshot.target_revision}' if target_wc_snapshot.target_revision else ''
                issues.append(ValidationIssue(
                    code='TARGET_REMOTE_BEHIND',
                    severity='block',
                    message=f'目标分支远端有新提交（至{rev_hint or "最新"}），请先更新本地目录后再预览合并。',
                    detail=f'当前本地 r{wc_info.revision}',
                ))

    target_rel = ''
    if target_remote_info is not None:
        target_rel = normalize_repo_rel_path(target_remote_info.relative_url)
    elif target_wc_snapshot is not None:
        target_rel = normalize_repo_rel_path(target_wc_snapshot.info.relative_url)

    proj_root = infer_project_root_from_target(target_rel) if target_rel else '/'
    project_id = f'auto:{expected_uuid[:8] or "repo"}:{proj_root}' if target_url else ''
    project_name = proj_root.strip('/').split('/')[-1] if proj_root not in ('', '/') else '自动识别仓库'
    direction_id = ''
    direction_label = ''

    # 即使尚未输入源地址，若目标目录明确是 PROD/TAG 也立即拦截
    if target_rel and source_info is None:
        dst_only_role = classify_branch_role(target_rel, project_root=proj_root)
        if dst_only_role in ('PROD', 'TAG'):
            issues.append(ValidationIssue(
                code='DIRECTION_NOT_ALLOWED',
                severity='block',
                message='目标工作副本指向生产分支（PROD）或 tags 标签目录，禁止通过本工具直接合入。',
                detail=f'目标={target_rel}',
            ))

    if source_info is not None and target_url:
        same_repo = not expected_uuid or source_info.repo_uuid == expected_uuid
        if not same_repo:
            issues.append(ValidationIssue(
                code='REPO_UUID_MISMATCH',
                severity='block',
                message='开发分支与目标目录不属于同一个 SVN 仓库，禁止跨仓库合并。',
                detail=f'源={source_info.repo_uuid}，目标={expected_uuid}',
            ))

        source_rel = normalize_repo_rel_path(source_info.relative_url)
        same_or_overlap = False
        try:
            if canonical_svn_url(source_info.url) == canonical_svn_url(target_url):
                same_or_overlap = True
                issues.append(ValidationIssue(
                    code='SOURCE_EQUALS_TARGET',
                    severity='block',
                    message='开发分支地址与目标分支地址相同，禁止自合并。',
                    detail=redact_svn_url(source_info.url),
                ))
            elif target_rel and _paths_overlap(source_rel, target_rel):
                same_or_overlap = True
                issues.append(ValidationIssue(
                    code='SOURCE_TARGET_OVERLAP',
                    severity='block',
                    message='源分支路径与目标分支路径存在父子包含关系，禁止合并。',
                    detail=f'源={source_rel}，目标={target_rel}',
                ))
        except ValueError:
            pass

        if proj_root != '/' and not _path_is_within_prefix(source_rel, proj_root):
            issues.append(ValidationIssue(
                code='PROJECT_OWNERSHIP_MISMATCH',
                severity='block',
                message=f'开发分支不在目标分支所属项目路径（`{proj_root}`）内，已拦截以防错合其他项目。',
                detail=f'源={source_rel}，目标={target_rel}',
            ))

        if same_repo and not same_or_overlap and target_remote_info is not None and source_info.repo_root:
            try:
                source_lineage = get_branch_ancestry_lineage(
                    source_info.url,
                    repo_root=source_info.repo_root,
                    peg_revision=source_info.revision,
                    cancel_token=cancel_token,
                )
                target_lineage = get_branch_ancestry_lineage(
                    target_remote_info.url,
                    repo_root=target_remote_info.repo_root or source_info.repo_root,
                    peg_revision=target_remote_info.revision,
                    cancel_token=cancel_token,
                )
                if not find_common_lineage_ancestors(source_lineage, target_lineage):
                    trunc_hint = '（谱系追溯达到跳数上限）' if (not source_lineage.complete or not target_lineage.complete) else ''
                    issues.append(ValidationIssue(
                        code='SOURCE_ANCESTRY_UNVERIFIED',
                        severity='block',
                        message=f'开发分支与目标分支缺少可核实的 SVN 共同祖先历史{trunc_hint}，已拦截。',
                        detail=f'源={source_rel}；目标={target_rel}',
                    ))
            except CodeMergeSvnError as exc:
                issues.append(ValidationIssue(
                    code='SOURCE_ANCESTRY_UNVERIFIED',
                    severity='block',
                    message=f'无法核实源分支与目标分支的 SVN 共同祖先：{redact_sensitive_text(str(exc))}',
                    detail=redact_sensitive_text(exc.stderr_text),
                ))

        dir_status, src_role, dst_role, dir_msg = assess_auto_merge_direction(
            source_rel,
            target_rel,
            project_root=proj_root,
        )
        direction_id = f'auto:{src_role}-to-{dst_role}'
        direction_label = f'{src_role} → {dst_role}'
        if dir_status == 'blocked':
            issues.append(ValidationIssue(
                code='DIRECTION_NOT_ALLOWED',
                severity='block',
                message=dir_msg,
                detail=f'源={redact_svn_url(source_info.url)}；目标={redact_svn_url(target_url)}',
            ))
        elif dir_status == 'needs_confirmation':
            try:
                cur_pair = (canonical_svn_url(source_info.url), canonical_svn_url(target_url))
            except ValueError:
                cur_pair = (source_info.url, target_url)
            if confirmed_direction_pair != cur_pair:
                issues.append(ValidationIssue(
                    code='DIRECTION_CONFIRMATION_REQUIRED',
                    severity='block',
                    message=dir_msg,
                    detail=f'源={redact_svn_url(source_info.url)}；目标={redact_svn_url(target_url)}',
                ))
            else:
                issues.append(ValidationIssue(
                    code='DIRECTION_CONFIRMED_BY_USER',
                    severity='info',
                    message=f'已由用户确认合并方向（{src_role} → {dst_role}）。',
                    detail=f'源={redact_svn_url(source_info.url)}；目标={redact_svn_url(target_url)}',
                ))

    verified_revs: list[int] = []
    if source_info is not None and normalized_revs:
        source_rel = normalize_repo_rel_path(source_info.relative_url)
        missing_revs: list[int] = []
        for rev in normalized_revs:
            try:
                entry = get_revision_log_entry(
                    source_info.url,
                    rev,
                    stop_on_copy=stop_on_copy,
                    peg_revision=source_info.revision,
                    cancel_token=cancel_token,
                )
            except CodeMergeSvnError as exc:
                issues.append(ValidationIssue(
                    code='REVISION_VERIFY_FAILED',
                    severity='block',
                    message=f'核验修订号 r{rev} 归属失败：{redact_sensitive_text(str(exc))}',
                    detail=redact_sensitive_text(exc.stderr_text),
                ))
                continue
            if entry is None or not _entry_touches_branch(entry, source_rel):
                missing_revs.append(rev)
            else:
                verified_revs.append(rev)
        if missing_revs:
            missing_text = '、'.join(f'r{r}' for r in missing_revs)
            issues.append(ValidationIssue(
                code='REVISION_NOT_IN_SOURCE_HISTORY',
                severity='block',
                message=f'以下提交号不属于该开发分支当前历史，已拒绝：{missing_text}',
                detail=f'源分支={source_rel}@r{source_info.revision}',
            ))

    verified_tuple = tuple(sorted(verified_revs))
    return Stage1PreflightReport(
        project_id=project_id,
        project_name=project_name,
        direction_id=direction_id,
        direction_label=direction_label,
        source_url=redact_svn_url(source_info.url) if source_info is not None else (clean_source_url or safe_raw_source),
        target_url=redact_svn_url(target_url),
        target_wc_path=clean_wc_path,
        client_info=client_info,
        source_info=source_info,
        target_remote_info=target_remote_info,
        target_wc_snapshot=target_wc_snapshot,
        selected_revisions=normalized_revs,
        verified_revisions=verified_tuple,
        execution_batches=build_execution_batches(verified_tuple or normalized_revs),
        issues=tuple(issues),
    )
