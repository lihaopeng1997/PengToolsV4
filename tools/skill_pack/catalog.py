# -*- coding: utf-8 -*-
"""Level-1 Skill Pack catalog & pure-Python YAML frontmatter parser."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import os
import re
from typing import Any, Literal

SKILL_SCOPES = frozenset({'quick_task', 'agent_workbench'})
_ASSET_SUBDIRS = ('assets', 'references')
_SAFE_ASSET_EXTS = frozenset({
    '.md', '.txt', '.json', '.sql', '.csv', '.yaml', '.yml', '.xml', '.html', '.htm',
})
_FRONTMATTER_RE = re.compile(r'^\ufeff?---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)')
_INLINE_LIST_RE = re.compile(r'^\[(.*)\]$')
_SAFE_SKILL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


@dataclass(frozen=True)
class SkillCatalogEntry:
    """Level-1 lightweight skill metadata entry."""

    skill_id: str
    title: str
    description: str
    scope: Literal['quick_task', 'agent_workbench'] = 'quick_task'
    allowed_tools: frozenset[str] | None = None
    verifier_id: str | None = None
    has_assets: bool = False
    source_path: str = ''
    file_name: str = ''
    builtin: bool = False
    enabled: bool = True


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1].strip()
    return text


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ''
    match = _INLINE_LIST_RE.match(text)
    if match:
        inner = match.group(1).strip()
        if not inner:
            return []
        items = [_strip_quotes(part) for part in inner.split(',')]
        return [item for item in items if item]
    low = text.lower()
    if low == 'true':
        return True
    if low == 'false':
        return False
    if low in {'null', 'none', '~'}:
        return None
    return _strip_quotes(text)


def parse_skill_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse an optional leading YAML-subset frontmatter block.

    Supports scalar key-value pairs, inline lists (``[a, b]``), and block lists
    (``- item``). Never executes YAML tags or arbitrary constructors.
    """
    raw = str(text or '')
    if raw.startswith('\ufeff'):
        raw = raw[1:]
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        return {}, raw.strip()

    header = match.group(1)
    body = raw[match.end():].strip()
    meta: dict[str, Any] = {}
    current_list_key: str | None = None

    for line in header.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.startswith('- ') and current_list_key is not None:
            item = _strip_quotes(stripped[2:])
            if item:
                bucket = meta.setdefault(current_list_key, [])
                if isinstance(bucket, list):
                    bucket.append(item)
            continue
        if ':' not in line:
            current_list_key = None
            continue
        key_raw, val_raw = line.split(':', 1)
        key = key_raw.strip().lower().replace('-', '_')
        if not key:
            current_list_key = None
            continue
        val_stripped = val_raw.strip()
        if not val_stripped:
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_scalar(val_stripped)
            current_list_key = None

    return meta, body


def normalize_allowed_tools(raw: Any) -> frozenset[str] | None:
    """Normalize ``allowed_tools`` metadata, strictly distinguishing absent vs empty vs invalid.

    - ``None`` (key omitted or explicit null): no tool restriction (host default applies).
    - ``[]`` or ``""`` (explicit empty list/string): ``frozenset()`` -> zero tools permitted.
    - Non-string, non-sequence types (e.g. bool/int/dict): Fail-Closed ``ValueError``.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(',') if part.strip()]
        return frozenset(parts)
    if isinstance(raw, (list, tuple, set, frozenset)):
        cleaned: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError('技能 allowed_tools 列表项必须是字符串工具名')
            text = item.strip()
            if text:
                cleaned.append(text)
        return frozenset(cleaned)
    raise ValueError(f'技能 allowed_tools 类型无效：{type(raw).__name__}')


def normalize_verifier_id(raw: Any) -> str | None:
    text = str(raw or '').strip()
    return text or None


def normalize_scope(raw: Any, default: Literal['quick_task', 'agent_workbench'] = 'quick_task') -> Literal['quick_task', 'agent_workbench']:
    text = str(raw or '').strip().lower()
    if text == 'agent_workbench':
        return 'agent_workbench'
    if text == 'quick_task':
        return 'quick_task'
    return default


def _directory_has_safe_assets(skill_dir: str) -> bool:
    if not skill_dir or not os.path.isdir(skill_dir):
        return False
    for sub in _ASSET_SUBDIRS:
        folder = os.path.join(skill_dir, sub)
        if not os.path.isdir(folder):
            continue
        try:
            for root, _dirs, files in os.walk(folder):
                for name in files:
                    ext = os.path.splitext(name)[1].lower()
                    if ext in _SAFE_ASSET_EXTS and os.path.isfile(os.path.join(root, name)):
                        return True
        except OSError:
            continue
    return False


def _read_header_preview(path: str, max_bytes: int = 8192) -> str:
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(max_bytes)
        return raw.decode('utf-8-sig', errors='ignore')
    except OSError:
        return ''


def build_catalog_entry(
    *,
    skill_id: str,
    source_path: str,
    file_name: str = '',
    title: str = '',
    description: str = '',
    scope: Literal['quick_task', 'agent_workbench'] = 'quick_task',
    allowed_tools: frozenset[str] | None = None,
    verifier_id: str | None = None,
    builtin: bool = False,
    enabled: bool = True,
    skill_dir: str = '',
) -> SkillCatalogEntry:
    """Build a :class:`SkillCatalogEntry`, merging frontmatter over defaults."""
    meta: dict[str, Any] = {}
    if source_path and os.path.isfile(source_path):
        meta, _ = parse_skill_frontmatter(_read_header_preview(source_path))

    resolved_id = str(skill_id or meta.get('id') or '').strip()
    resolved_title = str(title or meta.get('title') or meta.get('name') or resolved_id).strip()
    resolved_desc = str(description or meta.get('description') or meta.get('desc') or '').strip()
    resolved_scope = normalize_scope(meta.get('scope'), default=scope)
    fm_allowed = normalize_allowed_tools(meta.get('allowed_tools'))
    if allowed_tools is not None and fm_allowed is not None:
        resolved_allowed: frozenset[str] | None = allowed_tools & fm_allowed
    else:
        resolved_allowed = fm_allowed if fm_allowed is not None else allowed_tools
    resolved_verifier = normalize_verifier_id(meta.get('verifier_id')) or normalize_verifier_id(verifier_id)
    has_assets = _directory_has_safe_assets(skill_dir)

    return SkillCatalogEntry(
        skill_id=resolved_id,
        title=resolved_title or resolved_id,
        description=resolved_desc,
        scope=resolved_scope,
        allowed_tools=resolved_allowed,
        verifier_id=resolved_verifier,
        has_assets=has_assets,
        source_path=source_path,
        file_name=file_name or (os.path.basename(source_path) if source_path else ''),
        builtin=bool(builtin),
        enabled=bool(enabled),
    )


def scan_skill_catalog(
    roots: Sequence[str],
    *,
    certified_dir_ids: Iterable[str] = (),
    manifest_entries: Sequence[Mapping[str, Any]] | None = None,
    scope: str | None = None,
) -> list[SkillCatalogEntry]:
    """Scan controlled single ``.md`` files and explicitly certified ``<id>/SKILL.md`` packs.

    Uncertified subdirectories (such as external third-party skill trees containing
    hardcoded paths or non-PengTools tool names) are deliberately ignored.
    """
    certified = {str(item).strip() for item in certified_dir_ids if str(item or '').strip()}
    entries: dict[str, SkillCatalogEntry] = {}

    if manifest_entries:
        for item in manifest_entries:
            task = str(item.get('task') or item.get('id') or '').strip()
            if not task:
                continue
            fname = str(item.get('file') or '').strip()
            resolved_path = ''
            skill_dir = ''
            for root in roots:
                if not root or not os.path.isdir(root):
                    continue
                if fname and os.path.basename(fname) == fname and fname.lower().endswith('.md'):
                    candidate = os.path.join(root, fname)
                    if os.path.isfile(candidate):
                        resolved_path = candidate
                        break
                if _SAFE_SKILL_ID_RE.match(task):
                    dir_candidate = os.path.join(root, task, 'SKILL.md')
                    if os.path.isfile(dir_candidate):
                        resolved_path = dir_candidate
                        skill_dir = os.path.join(root, task)
                        break
            entry = build_catalog_entry(
                skill_id=task,
                source_path=resolved_path,
                file_name=fname,
                title=str(item.get('title') or task),
                description=str(item.get('desc') or item.get('description') or ''),
                scope=normalize_scope(item.get('scope'), default='quick_task'),
                allowed_tools=normalize_allowed_tools(item.get('allowed_tools')),
                verifier_id=normalize_verifier_id(item.get('verifier_id')),
                builtin=bool(item.get('builtin', False)),
                enabled=bool(item.get('enabled', True)),
                skill_dir=skill_dir,
            )
            entries[entry.skill_id] = entry
    else:
        for root in roots:
            if not root or not os.path.isdir(root):
                continue
            try:
                names = sorted(os.listdir(root))
            except OSError:
                continue
            for name in names:
                full = os.path.join(root, name)
                if os.path.isfile(full) and name.lower().endswith('.md'):
                    stem = os.path.splitext(name)[0]
                    if stem in entries:
                        continue
                    entries[stem] = build_catalog_entry(
                        skill_id=stem,
                        source_path=full,
                        file_name=name,
                    )
                elif os.path.isdir(full) and name in certified and _SAFE_SKILL_ID_RE.match(name):
                    skill_md = os.path.join(full, 'SKILL.md')
                    if os.path.isfile(skill_md) and name not in entries:
                        entries[name] = build_catalog_entry(
                            skill_id=name,
                            source_path=skill_md,
                            file_name='SKILL.md',
                            skill_dir=full,
                        )

    result = [entries[key] for key in sorted(entries)]
    if scope is not None:
        result = [item for item in result if item.scope == scope]
    return result
