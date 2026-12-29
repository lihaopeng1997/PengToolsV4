# -*- coding: utf-8 -*-
"""AI 代码合并项目与方向规则持久化存储（独立于需求台账与系统配置）。"""

from __future__ import annotations

import json
import os
import tempfile
import uuid

from config import CODE_MERGE_PROJECTS_FILE
from tools.code_merge.models import (
    DEFAULT_DIRECTION_ID,
    DEFAULT_SOURCE_ROLE,
    DEFAULT_TARGET_ROLE,
    DirectionRule,
    MergeProjectConfig,
)
from tools.code_merge.svn_readonly import (
    normalize_repo_rel_path,
    redact_sensitive_text,
    redact_svn_url,
    validate_svn_url,
)

CONFIG_SCHEMA_VERSION = 1


class ProjectConfigError(ValueError):
    """项目配置格式或规则不合法。"""


def default_dev_to_int_rule(
    *,
    target_svn_url: str = '',
    target_wc_path: str = '',
    source_url_prefixes: tuple[str, ...] = (),
) -> DirectionRule:
    """构造首期默认单向规则：DEV → INT。"""
    return DirectionRule(
        rule_id=DEFAULT_DIRECTION_ID,
        label=f'{DEFAULT_SOURCE_ROLE} → {DEFAULT_TARGET_ROLE}',
        source_role=DEFAULT_SOURCE_ROLE,
        target_role=DEFAULT_TARGET_ROLE,
        target_svn_url=target_svn_url,
        target_wc_path=target_wc_path,
        source_url_prefixes=tuple(source_url_prefixes),
        enabled=True,
    )


def _normalize_prefix_pattern(raw: str) -> str:
    """规范化可选的辅助源分支前缀，严格保留 `*` 前的目录斜杠边界并拒绝凭据/查询参数/片段。"""
    text = str(raw or '').strip()
    if not text:
        return ''
    if '?' in text or '#' in text:
        raise ProjectConfigError(
            '源分支前缀禁止包含查询参数（?）或片段（#），请移除后重试。'
        )
    if '://' in text:
        if '*' in text:
            head, tail = text.split('*', 1)
            had_slash = head.endswith('/') or head.endswith('\\')
            try:
                base = validate_svn_url(head.rstrip('/\\'))
            except ValueError as exc:
                raise ProjectConfigError(f'源分支前缀地址无效：{redact_sensitive_text(str(exc))}') from exc
            return f'{base}/' + '*' + tail if had_slash else f'{base}*' + tail
        try:
            return validate_svn_url(text)
        except ValueError as exc:
            raise ProjectConfigError(f'源分支前缀地址无效：{redact_sensitive_text(str(exc))}') from exc
    # 拒绝不带协议头但包含 user:pass@ 或前导 @ 凭据的字符串被当作相对路径保存（固定提示，不回显用户输入）
    first_seg = text.lstrip('/\\').split('/', 1)[0]
    if '@' in first_seg and (':' in first_seg.split('@', 1)[0] or not text.startswith('/')):
        raise ProjectConfigError(
            '源分支前缀禁止包含用户名或密码等凭据信息，请移除凭据后重试。'
        )
    if '*' in text:
        head, tail = text.split('*', 1)
        had_slash = head.endswith('/') or head.endswith('\\')
        norm_head = normalize_repo_rel_path(head) if head.strip('/\\') else '/'
        if had_slash:
            return (norm_head.rstrip('/') + '/*' + tail) if norm_head != '/' else ('/*' + tail)
        return norm_head + '*' + tail
    return normalize_repo_rel_path(text)


def validate_project_config(project: MergeProjectConfig) -> MergeProjectConfig:
    """校验并规范化单个项目配置；失败时抛出 ProjectConfigError。"""
    name = str(project.name or '').strip()
    if not name:
        raise ProjectConfigError('项目名称不能为空。')

    project_id = str(project.project_id or '').strip() or f'proj-{uuid.uuid4().hex[:10]}'
    repo_uuid = str(project.repo_uuid or '').strip()
    repo_root_url = ''
    if str(project.repo_root_url or '').strip():
        try:
            repo_root_url = validate_svn_url(project.repo_root_url)
        except ValueError as exc:
            raise ProjectConfigError(f'仓库根地址无效：{exc}') from exc

    project_path_prefix = ''
    if str(project.project_path_prefix or '').strip():
        project_path_prefix = normalize_repo_rel_path(project.project_path_prefix)

    if not project.directions:
        raise ProjectConfigError('每个项目至少需要配置一条允许的合并方向（例如 DEV → INT）。')

    seen_rule_ids: set[str] = set()
    normalized_rules: list[DirectionRule] = []
    for idx, rule in enumerate(project.directions):
        rule_id = str(rule.rule_id or '').strip() or f'dir-{idx + 1}'
        if rule_id in seen_rule_ids:
            raise ProjectConfigError(f'方向规则标识重复：{rule_id}')
        seen_rule_ids.add(rule_id)

        source_role = str(rule.source_role or '').strip()
        target_role = str(rule.target_role or '').strip()
        if not source_role or not target_role:
            raise ProjectConfigError(f'方向规则 {rule_id} 缺少源角色或目标角色。')
        if source_role.casefold() == target_role.casefold():
            raise ProjectConfigError(f'方向规则 {rule_id} 不允许源角色与目标角色相同（{source_role}）。')

        label = str(rule.label or '').strip() or f'{source_role} → {target_role}'
        try:
            target_url = validate_svn_url(rule.target_svn_url)
        except ValueError as exc:
            raise ProjectConfigError(f'方向「{label}」的目标 SVN 地址无效：{exc}') from exc

        target_wc = str(rule.target_wc_path or '').strip()
        if not target_wc:
            raise ProjectConfigError(f'方向「{label}」必须配置专用目标工作副本本地目录。')

        prefixes: list[str] = []
        for item in rule.source_url_prefixes:
            cleaned = _normalize_prefix_pattern(item)
            if cleaned and cleaned not in prefixes:
                prefixes.append(cleaned)

        normalized_rules.append(DirectionRule(
            rule_id=rule_id,
            label=label,
            source_role=source_role,
            target_role=target_role,
            target_svn_url=target_url,
            target_wc_path=os.path.normpath(target_wc),
            source_url_prefixes=tuple(prefixes),
            enabled=bool(rule.enabled),
        ))

    approved_model_id = str(project.approved_model_id or '').strip()
    approved_model_hosts: list[str] = []
    for raw_host in project.approved_model_hosts:
        h = str(raw_host or '').strip().lower().rstrip('.')
        if not h:
            continue
        if any(ch in h for ch in ('/', '?', '#', '@', ' ', '\t', '\r', '\n')):
            raise ProjectConfigError('获准内网模型主机白名单仅允许填写主机名或 IP（不含协议、路径、端口或凭据）。')
        if h.startswith('[') and h.endswith(']'):
            h = h[1:-1]
        if h and h not in approved_model_hosts:
            approved_model_hosts.append(h)

    return MergeProjectConfig(
        project_id=project_id,
        name=name,
        repo_uuid=repo_uuid,
        repo_root_url=repo_root_url,
        project_path_prefix=project_path_prefix,
        directions=tuple(normalized_rules),
        notes=str(project.notes or '').strip(),
        approved_model_id=approved_model_id,
        approved_model_hosts=tuple(approved_model_hosts),
    )


def _atomic_write_json(target: str, payload: dict) -> None:
    directory = os.path.dirname(os.path.abspath(target)) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.code-merge-', suffix='.tmp', dir=directory, text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, target)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def load_projects(path: str | None = None, *, strict: bool = False) -> list[MergeProjectConfig]:
    """读取所有项目合并配置。文件不存在时返回空列表；损坏时 strict=True 抛错。"""
    target = path or CODE_MERGE_PROJECTS_FILE
    if not os.path.exists(target):
        return []
    try:
        with open(target, 'r', encoding='utf-8') as stream:
            payload = json.load(stream)
    except (OSError, ValueError, TypeError) as exc:
        if strict:
            raise ProjectConfigError(f'无法读取项目合并配置：{exc}') from exc
        return []

    if isinstance(payload, dict):
        items = payload.get('projects', [])
        if not isinstance(items, list):
            if strict:
                raise ProjectConfigError('项目合并配置文件格式损坏（projects 字段不是列表）。')
            return []
    elif isinstance(payload, list):
        items = payload
    else:
        if strict:
            raise ProjectConfigError('项目合并配置文件格式损坏。')
        return []

    projects: list[MergeProjectConfig] = []
    for raw in items:
        if not isinstance(raw, dict):
            if strict:
                raise ProjectConfigError('项目合并配置文件包含非法项目条目。')
            continue
        proj = MergeProjectConfig.from_dict(raw)
        if proj.project_id and proj.name:
            projects.append(proj)
    return projects


def save_projects(projects: list[MergeProjectConfig], path: str | None = None) -> list[MergeProjectConfig]:
    """校验并原子写入项目合并配置（不覆盖损坏文件，确保项目 ID 与名称唯一）。"""
    target = path or CODE_MERGE_PROJECTS_FILE
    if os.path.exists(target):
        load_projects(target, strict=True)

    normalized: list[MergeProjectConfig] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for item in projects:
        clean = validate_project_config(item)
        if clean.project_id in seen_ids:
            raise ProjectConfigError(f'存在重复的项目 ID：{clean.project_id}')
        name_key = clean.name.casefold()
        if name_key in seen_names:
            raise ProjectConfigError(f'存在重复的项目名称：{clean.name}')
        seen_ids.add(clean.project_id)
        seen_names.add(name_key)
        normalized.append(clean)

    payload = {
        'schema_version': CONFIG_SCHEMA_VERSION,
        'projects': [item.to_dict() for item in normalized],
    }
    _atomic_write_json(target, payload)
    return normalized


def upsert_project(project: MergeProjectConfig, path: str | None = None) -> tuple[MergeProjectConfig, list[MergeProjectConfig]]:
    """新增或更新单个项目配置并返回保存后的结果。"""
    clean = validate_project_config(project)
    existing = load_projects(path, strict=True)
    updated: list[MergeProjectConfig] = []
    replaced = False
    for item in existing:
        if item.project_id == clean.project_id:
            updated.append(clean)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        updated.append(clean)
    saved = save_projects(updated, path=path)
    return clean, saved


def delete_project(project_id: str, path: str | None = None) -> list[MergeProjectConfig]:
    """删除指定项目配置。"""
    key = str(project_id or '').strip()
    existing = load_projects(path, strict=True)
    remaining = [item for item in existing if item.project_id != key]
    return save_projects(remaining, path=path)
