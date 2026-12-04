# -*- coding: utf-8 -*-
"""Level-2 & Level-3 Skill Pack loader with strict path containment and zero script execution."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import ntpath
import os
import re

from .catalog import (
    SkillCatalogEntry,
    build_catalog_entry,
    normalize_allowed_tools,
    normalize_scope,
    normalize_verifier_id,
    parse_skill_frontmatter,
)

MAX_SKILL_BYTES = 32 * 1024
MAX_ASSET_BYTES = 64 * 1024

ALLOWED_ASSET_EXTENSIONS = frozenset({
    '.md', '.txt', '.json', '.sql', '.csv', '.yaml', '.yml', '.xml', '.html', '.htm',
})
FORBIDDEN_SCRIPT_EXTENSIONS = frozenset({
    '.py', '.pyw', '.sh', '.bash', '.zsh', '.ps1', '.psm1', '.bat', '.cmd',
    '.vbs', '.vbe', '.js', '.mjs', '.cjs', '.ts', '.exe', '.dll', '.com', '.msi',
})
_ASSET_SUBDIRS = ('assets', 'references')
_SAFE_SKILL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


class SkillPackSecurityError(ValueError):
    """Raised when a skill or asset path violates containment or read-only policy."""


@dataclass(frozen=True)
class LoadedSkill:
    """Level-2 loaded skill with parsed metadata, body text, and version hash."""

    entry: SkillCatalogEntry
    body: str
    raw_content: str
    version_hash: str
    skill_dir: str = ''


def _is_inside(path: str, root: str) -> bool:
    real_path = os.path.normcase(os.path.realpath(path))
    real_root = os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath((real_path, real_root)) == real_root
    except ValueError:
        return False


def _validate_single_md_name(filename: str) -> str:
    cleaned = str(filename or '').strip()
    if (
        not cleaned
        or cleaned != ntpath.basename(cleaned)
        or '/' in cleaned
        or '\\' in cleaned
        or ':' in cleaned
        or not cleaned.lower().endswith('.md')
    ):
        raise SkillPackSecurityError('技能清单只能引用单个 Markdown 文件')
    return cleaned


def _read_bounded_utf8(path: str, max_bytes: int, label: str) -> str:
    with open(path, 'rb') as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f'{label}超过 {max_bytes // 1024} KB')
    try:
        text = raw.decode('utf-8-sig').strip()
    except UnicodeDecodeError:
        raise ValueError(f'{label}须为 UTF-8 文本') from None
    if not text:
        raise ValueError(f'{label}为空')
    return text


def load_skill(
    skill_id: str,
    *,
    roots: Sequence[str],
    file_hint: str = '',
    fallback: str = '',
    scope: str = 'quick_task',
    title: str = '',
    description: str = '',
    allowed_tools: frozenset[str] | None = None,
    verifier_id: str | None = None,
    builtin: bool = False,
    enabled: bool = True,
    allow_directory_pack: bool = True,
) -> LoadedSkill:
    """Load Level-2 skill body and Level-1 frontmatter metadata from controlled roots."""
    sid = str(skill_id or '').strip()
    if not sid:
        raise ValueError('skill_id 不能为空')

    fname = _validate_single_md_name(file_hint) if file_hint else ''
    resolved_path = ''
    skill_dir = ''

    for root in roots:
        if not root:
            continue
        if fname:
            candidate = os.path.join(root, fname)
            if not _is_inside(candidate, root):
                raise SkillPackSecurityError('技能文件超出受控目录')
            if os.path.isfile(candidate):
                resolved_path = candidate
                break
        if allow_directory_pack and _SAFE_SKILL_ID_RE.match(sid):
            dir_path = os.path.join(root, sid)
            skill_md = os.path.join(dir_path, 'SKILL.md')
            if os.path.isfile(skill_md):
                if not _is_inside(skill_md, root) or not _is_inside(dir_path, root):
                    raise SkillPackSecurityError('技能包目录超出受控范围')
                resolved_path = skill_md
                skill_dir = dir_path
                break
        if not fname and _SAFE_SKILL_ID_RE.match(sid):
            candidate = os.path.join(root, f'{sid}.md')
            if os.path.isfile(candidate):
                if not _is_inside(candidate, root):
                    raise SkillPackSecurityError('技能文件超出受控目录')
                resolved_path = candidate
                break

    if resolved_path:
        raw_content = _read_bounded_utf8(resolved_path, MAX_SKILL_BYTES, '技能正文')
    elif fallback:
        raw_content = str(fallback).strip()
    else:
        raise FileNotFoundError(f'找不到技能正文：{sid}')

    meta, body = parse_skill_frontmatter(raw_content)
    effective_body = body or raw_content
    version_hash = hashlib.sha256(raw_content.encode('utf-8')).hexdigest()

    entry = build_catalog_entry(
        skill_id=sid,
        source_path=resolved_path,
        file_name=fname or (os.path.basename(resolved_path) if resolved_path else ''),
        title=str(title or meta.get('title') or sid),
        description=str(description or meta.get('description') or meta.get('desc') or ''),
        scope=normalize_scope(meta.get('scope') or scope),
        allowed_tools=allowed_tools,
        verifier_id=normalize_verifier_id(meta.get('verifier_id')) or normalize_verifier_id(verifier_id),
        builtin=builtin,
        enabled=enabled,
        skill_dir=skill_dir,
    )
    if not resolved_path:
        # Merge inline fallback frontmatter if fallback itself carried frontmatter.
        fm_tools = normalize_allowed_tools(meta.get('allowed_tools'))
        merged_tools = (
            (allowed_tools & fm_tools) if (allowed_tools is not None and fm_tools is not None)
            else (fm_tools if fm_tools is not None else allowed_tools)
        )
        entry = SkillCatalogEntry(
            skill_id=entry.skill_id,
            title=entry.title,
            description=entry.description,
            scope=entry.scope,
            allowed_tools=merged_tools,
            verifier_id=normalize_verifier_id(meta.get('verifier_id')) or entry.verifier_id,
            has_assets=False,
            source_path='',
            file_name=entry.file_name,
            builtin=entry.builtin,
            enabled=entry.enabled,
        )

    return LoadedSkill(
        entry=entry,
        body=effective_body,
        raw_content=raw_content,
        version_hash=version_hash,
        skill_dir=skill_dir,
    )


def _validate_asset_rel_path(rel_path: str) -> str:
    raw = str(rel_path or '').strip()
    if not raw or '\x00' in raw:
        raise SkillPackSecurityError('技能资源路径无效')
    if os.path.isabs(raw) or ':' in raw or raw.startswith(('/', '\\')):
        raise SkillPackSecurityError('技能资源路径必须为相对路径')
    normalized = raw.replace('\\', '/')
    parts = [part for part in normalized.split('/') if part]
    if not parts or any(part in {'.', '..'} for part in parts):
        raise SkillPackSecurityError('技能资源路径禁止目录穿越')
    if parts[0].lower() not in _ASSET_SUBDIRS:
        raise SkillPackSecurityError('仅允许读取技能包 assets/ 或 references/ 下的只读参考资料')
    ext = os.path.splitext(parts[-1])[1].lower()
    if ext in FORBIDDEN_SCRIPT_EXTENSIONS:
        raise SkillPackSecurityError(f'禁止读取或执行脚本类技能附件：{ext}')
    if ext not in ALLOWED_ASSET_EXTENSIONS:
        raise SkillPackSecurityError(f'不支持的技能参考资料格式：{ext or "(无扩展名)"}')
    return os.path.join(*parts)


def list_skill_assets(skill_dir: str) -> list[str]:
    """List readable non-script reference assets inside a skill pack directory."""
    if not skill_dir or not os.path.isdir(skill_dir):
        return []
    found: list[str] = []
    real_skill_dir = os.path.realpath(skill_dir)
    for sub in _ASSET_SUBDIRS:
        folder = os.path.join(real_skill_dir, sub)
        if not os.path.isdir(folder) or not _is_inside(folder, real_skill_dir):
            continue
        for root, _dirs, files in os.walk(folder):
            if not _is_inside(root, real_skill_dir):
                continue
            for name in sorted(files):
                ext = os.path.splitext(name)[1].lower()
                if ext in FORBIDDEN_SCRIPT_EXTENSIONS or ext not in ALLOWED_ASSET_EXTENSIONS:
                    continue
                full = os.path.join(root, name)
                if os.path.isfile(full) and not os.path.islink(full) and _is_inside(full, real_skill_dir):
                    rel = os.path.relpath(full, real_skill_dir).replace('\\', '/')
                    found.append(rel)
    return sorted(found)


def read_skill_asset(
    skill_dir: str,
    rel_path: str,
    *,
    allowed_roots: Sequence[str] | None = None,
) -> str:
    """Level-3 controlled read-only asset reader.

    Enforces realpath containment, refuses symlinks, blocks executable scripts,
    and caps asset size at ``MAX_ASSET_BYTES``.
    """
    base = str(skill_dir or '').strip()
    if not base or not os.path.isdir(base):
        raise SkillPackSecurityError('技能包目录不存在')
    if allowed_roots is not None:
        if not any(_is_inside(base, root) for root in allowed_roots if root):
            raise SkillPackSecurityError('技能包目录不在受控根目录下')

    safe_rel = _validate_asset_rel_path(rel_path)
    candidate = os.path.join(base, safe_rel)
    if os.path.islink(candidate):
        raise SkillPackSecurityError('禁止通过符号链接读取技能资源')
    if not _is_inside(candidate, base):
        raise SkillPackSecurityError('技能资源路径越界')
    if allowed_roots is not None and not any(_is_inside(candidate, root) for root in allowed_roots if root):
        raise SkillPackSecurityError('技能资源路径超出受控根目录')
    if not os.path.isfile(candidate):
        raise FileNotFoundError(f'技能参考资料不存在：{rel_path}')
    return _read_bounded_utf8(candidate, MAX_ASSET_BYTES, '技能参考资料')
