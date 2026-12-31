# -*- coding: utf-8 -*-
"""PTools Harness 项目包与技能安装。

内置约定：resources/harness/projects/<id>/
用户覆盖：data/harness/projects/<id>/ 与 data/harness/skills/
不把业务源码打进 EXE；CodeGraph 可选，默认用 MyBatis XML 抽表名。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import ntpath
import os
import re
import shutil
import sys
import tempfile
import uuid

from config import (
    HARNESS_PROJECTS_DIR,
    HARNESS_SKILLS_DIR,
    HARNESS_SKILLS_FILE,
    ensure_config_dir,
)

_TABLE_RE = re.compile(
    r'\b(?:from|join|into|update)\s+([A-Za-z][A-Za-z0-9_]*)',
    re.IGNORECASE,
)
_SKIP_TABLES = frozenset({'dual', 'xml', 'select', 'where'})

# 内置默认任务清单（代码常量）；用户 skills.json 同名 task 覆盖内置，其余追加。
DEFAULT_TASKS = [
    {'task': 'sql.draft', 'file': 'sql.md', 'title': '生成 SQL 草案', 'desc': '自然语言转 SQL', 'enabled': True, 'builtin': True},
    {'task': 'sql.optimize', 'file': 'sql_optimize.md', 'title': '优化 SQL', 'desc': '优化已有 SQL', 'enabled': True, 'builtin': True},
    {'task': 'sql.rollback', 'file': 'sql_rollback.md', 'title': '生成回滚 SQL', 'desc': '根据升级 SQL 智能生成回滚脚本', 'enabled': True, 'builtin': True},
    {'task': 'linux.query', 'file': 'log_query.md', 'title': 'Linux 只读查询', 'desc': '自然语言转只读命令', 'enabled': True, 'builtin': True},
    {'task': 'mongo.query', 'file': 'mongo_query.md', 'title': 'Mongo 查询', 'desc': '自然语言查 Mongo', 'enabled': True, 'builtin': True},
    {'task': 'redis.query', 'file': 'redis_query.md', 'title': 'Redis 查询', 'desc': '自然语言查 Redis', 'enabled': True, 'builtin': True},
    {'task': 'business_flow_html', 'file': 'business_flow_html.md', 'title': '业务流程 HTML',
     'desc': '根据工作区源码生成离线业务流程页', 'enabled': True, 'builtin': True,
     'scope': 'agent_workbench', 'verifier_id': 'html_document_v2'},
]

MAX_SKILL_BYTES = 32 * 1024
SKILL_SCOPES = {'quick_task', 'agent_workbench'}
_MANIFEST_RECOVERY_MESSAGE = '无法读取技能清单。请修复 skills.json 或从备份恢复后重试。'


class SkillManifestError(ValueError):
    """The user skill manifest exists but cannot be safely modified."""


@dataclass(frozen=True)
class SkillSnapshot:
    id: str
    title: str
    version_hash: str
    content: str
    allowed_tools: frozenset[str] | None = None
    verifier_id: str | None = None
    skill_dir: str = ''
    has_assets: bool = False


def _builtin_root() -> str:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, 'resources', 'harness', 'projects')


def _ensure_user_dirs():
    ensure_config_dir()
    os.makedirs(HARNESS_SKILLS_DIR, exist_ok=True)
    os.makedirs(HARNESS_PROJECTS_DIR, exist_ok=True)


def _read_profile(folder: str) -> dict | None:
    path = os.path.join(folder, 'profile.json')
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = str(data.get('id') or os.path.basename(folder)).strip()
    if not pid:
        return None
    data['id'] = pid
    data['name'] = str(data.get('name') or pid)
    data['_folder'] = folder
    return data


def list_projects() -> list[dict]:
    found: dict[str, dict] = {}
    builtin = _builtin_root()
    if os.path.isdir(builtin):
        for name in sorted(os.listdir(builtin)):
            profile = _read_profile(os.path.join(builtin, name))
            if profile:
                found[profile['id']] = profile
    if os.path.isdir(HARNESS_PROJECTS_DIR):
        for name in sorted(os.listdir(HARNESS_PROJECTS_DIR)):
            profile = _read_profile(os.path.join(HARNESS_PROJECTS_DIR, name))
            if profile:
                found[profile['id']] = profile
    return [found[key] for key in sorted(found)]


def load_project(project_id: str) -> dict:
    """加载显式指定的项目配置；空字符串表示未绑定项目（返回空字典），未知 ID 显式 Fail-Closed 抛错。"""
    wanted = str(project_id or '').strip()
    if not wanted:
        return {}
    for item in list_projects():
        if item.get('id') == wanted:
            return item
    raise ValueError(f'未知项目配置：{wanted}')


def active_project_id(cfg=None) -> str:
    """返回当前显式绑定的项目 ID；未配置时返回空字符串，不再静默默认绑定 prpcar。"""
    if isinstance(cfg, dict):
        return str(cfg.get('project_id') or '').strip()
    from tools.intranet_llm import load_ai_local
    return str(load_ai_local().get('project_id') or '').strip()


def _inside(path: str, root: str) -> bool:
    path, root = (os.path.normcase(os.path.realpath(value)) for value in (path, root))
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def _skill_path(root: str, filename: str) -> str:
    if filename != ntpath.basename(filename) or not filename.lower().endswith('.md') or ':' in filename:
        raise ValueError('技能清单只能引用单个 Markdown 文件')
    path = os.path.join(root, filename)
    if not _inside(path, root):
        raise ValueError('技能文件超出受控目录')
    return path


def _read_skill(path: str) -> str:
    with open(path, 'rb') as stream:
        raw = stream.read(MAX_SKILL_BYTES + 1)
    if len(raw) > MAX_SKILL_BYTES:
        raise ValueError(f'技能正文超过 {MAX_SKILL_BYTES // 1024} KB')
    try:
        text = raw.decode('utf-8-sig').strip()
    except UnicodeDecodeError:
        raise ValueError('技能正文须为 UTF-8 Markdown') from None
    if not text:
        raise ValueError('技能正文为空')
    return text


def _skill_search_roots(project: dict | None = None) -> list[str]:
    roots = [HARNESS_SKILLS_DIR]
    folder = str(project.get('_folder') or '') if isinstance(project, dict) else ''
    if folder:
        project_skills = os.path.join(folder, 'skills')
        if not any(_inside(project_skills, root) and _inside(project_skills, folder)
                   for root in (HARNESS_PROJECTS_DIR, _builtin_root())):
            raise ValueError('项目技能目录超出受控范围')
        roots.append(project_skills)
    bundle = getattr(sys, '_MEIPASS', None)
    if bundle:
        roots.append(os.path.join(bundle, 'resources', 'ai_skills'))
    roots.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'resources', 'ai_skills'))
    return roots


def load_skill_text(filename: str, fallback: str, project: dict | None = None) -> str:
    from tools.skill_pack.catalog import parse_skill_frontmatter

    if project is None:
        pid = active_project_id()
        project = load_project(pid) if pid else {}
    roots = _skill_search_roots(project)
    for root in roots:
        path = _skill_path(root, filename)
        try:
            raw = _read_skill(path)
            _meta, body = parse_skill_frontmatter(raw)
            return body or raw
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError('无法读取技能正文') from None
    return fallback


def list_skill_catalog(*, scope: str | None = None, strict: bool = False, project: dict | None = None):
    """Return Level-1 progressive SkillCatalogEntry metadata without eagerly reading full bodies."""
    from tools.skill_pack.catalog import scan_skill_catalog

    if project is None:
        pid = active_project_id()
        project = load_project(pid) if pid else {}
    tasks = list_tasks(scope=scope, strict=strict)
    return scan_skill_catalog(_skill_search_roots(project), manifest_entries=tasks, scope=scope)


def load_workbench_skill(task: str, cfg: dict) -> SkillSnapshot:
    from tools.skill_pack.catalog import normalize_allowed_tools, normalize_verifier_id
    from tools.skill_pack.loader import load_skill

    item = next((item for item in list_tasks(scope='agent_workbench', strict=True) if item['task'] == task), None)
    if item is None or not item['enabled']:
        raise ValueError('所选技能已停用、被删除或不适用于 Agent 工作台')
    pid = active_project_id(cfg)
    project = load_project(pid) if pid else {}
    roots = _skill_search_roots(project)
    try:
        loaded = load_skill(
            task,
            roots=roots,
            file_hint=str(item.get('file') or ''),
            scope='agent_workbench',
            title=str(item.get('title') or task),
            description=str(item.get('desc') or ''),
            allowed_tools=normalize_allowed_tools(item.get('allowed_tools')),
            verifier_id=normalize_verifier_id(item.get('verifier_id')),
            builtin=bool(item.get('builtin', False)),
            enabled=True,
        )
    except FileNotFoundError:
        raise ValueError('找不到所选技能的正文文件') from None
    return SkillSnapshot(
        id=task,
        title=loaded.entry.title or item['title'],
        version_hash=loaded.version_hash,
        content=loaded.body,
        allowed_tools=loaded.entry.allowed_tools,
        verifier_id=loaded.entry.verifier_id,
        skill_dir=loaded.skill_dir,
        has_assets=loaded.entry.has_assets,
    )


def project_context(project: dict | None = None) -> str:
    if project is None:
        pid = active_project_id()
        project = load_project(pid) if pid else {}
    if not isinstance(project, dict) or not project.get('id'):
        return ''
    lines = [
        f"当前项目：{project.get('name') or project.get('id')}（{project.get('id')}）",
        f"SQL 方言：{project.get('dialect') or 'oracle'}",
    ]
    prefixes = project.get('table_prefixes') or []
    if prefixes:
        lines.append('表前缀：' + '、'.join(str(item) for item in prefixes))
    tables = list(project.get('key_tables') or [])
    extra_path = os.path.join(str(project.get('_folder') or ''), 'tables.json')
    try:
        with open(extra_path, 'r', encoding='utf-8') as stream:
            extra = json.load(stream)
        if isinstance(extra, list):
            tables.extend(str(item) for item in extra if item)
    except (OSError, ValueError, TypeError):
        pass
    uniq = []
    for name in tables:
        text = str(name).strip()
        if text and text not in uniq:
            uniq.append(text)
    if uniq:
        lines.append('常见表：' + '、'.join(uniq[:40]))
    for hint in project.get('log_hints') or []:
        lines.append(str(hint))
    return '\n'.join(lines)


def _manifest_payload() -> dict:
    try:
        with open(HARNESS_SKILLS_FILE, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
    except FileNotFoundError:
        if not os.path.lexists(HARNESS_SKILLS_FILE):
            return {}
        raise SkillManifestError(_MANIFEST_RECOVERY_MESSAGE) from None
    except (OSError, ValueError):
        raise SkillManifestError(_MANIFEST_RECOVERY_MESSAGE) from None
    tasks = data.get('tasks', []) if isinstance(data, dict) else None
    if not isinstance(tasks, list) or any(
        not isinstance(item, dict) or not str(item.get('task') or '').strip() for item in tasks
    ):
        raise SkillManifestError(_MANIFEST_RECOVERY_MESSAGE)
    return data


def _read_skills_manifest() -> list[dict]:
    """保留未知任务字段，供下次保存原样写回。"""
    tasks = _manifest_payload().get('tasks', [])
    cleaned = []
    for item in tasks:
        task = str(item.get('task') or '').strip()
        cleaned.append({
            **item,
            'task': task,
            'file': str(item.get('file') or '').strip(),
            'title': str(item.get('title') or task).strip(),
            'desc': str(item.get('desc') or '').strip(),
            'enabled': bool(item.get('enabled', True)),
        })
    return cleaned


def list_tasks(*, scope: str | None = None, strict: bool = False) -> list[dict]:
    """合并内置默认清单与用户 skills.json：同名 task 用户覆盖内置，其余追加。"""
    merged: dict[str, dict] = {}
    for item in DEFAULT_TASKS:
        merged[str(item['task'])] = dict(item)
    try:
        overrides = _read_skills_manifest()
    except SkillManifestError:
        if strict:
            raise
        overrides = []  # Built-in quick tasks remain available without editing the damaged manifest.
    for item in overrides:
        task = str(item['task'])
        if task in merged:
            # 用户覆盖内置：保留 builtin=True 标记（不可删，仅可停用），其余字段覆盖
            base = merged[task]
            base.update({key: value for key, value in item.items() if key != 'builtin'})
            base['builtin'] = True
        else:
            merged[task] = {**item, 'builtin': False}
    result = []
    for key in sorted(merged):
        item = merged[key]
        item.setdefault('scope', 'quick_task')
        if scope is None or item['scope'] == scope:
            result.append(item)
    return result


def find_task(task: str, *, scope: str = 'quick_task') -> dict | None:
    """只在当前入口的合并清单中查找，保留停用状态。"""
    wanted = str(task or '').strip()
    for item in list_tasks(scope=scope):
        if item.get('task') == wanted:
            return item
    return None


def is_task_enabled(task: str, *, scope: str = 'quick_task') -> bool:
    entry = find_task(task, scope=scope)
    return bool(entry and entry['enabled'])


def resolve_task_file(task: str, *, scope: str = 'quick_task') -> str | None:
    """返回指定入口下已启用任务的技能文件名。"""
    entry = find_task(task, scope=scope)
    if not entry or not entry['enabled']:
        return None
    return str(entry.get('file') or '').strip() or None


def _write_skills_manifest(tasks: list[dict]) -> None:
    _ensure_user_dirs()
    payload = _manifest_payload()
    payload['tasks'] = tasks
    stream = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False,
                                         dir=os.path.dirname(os.path.abspath(HARNESS_SKILLS_FILE)))
    try:
        with stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
        os.replace(stream.name, HARNESS_SKILLS_FILE)
    finally:
        if os.path.exists(stream.name):
            os.remove(stream.name)


def add_task(task: str, file: str, title: str = '', desc: str = '', *, scope: str = 'quick_task') -> None:
    """注册一个用户级 task（写入 skills.json，不覆盖内置文件本身）。

    与内置同名视为重复（应改用 update_task 覆盖），避免误覆盖内置语义。
    """
    task = str(task or '').strip()
    file = str(file or '').strip()
    if not task or not file:
        raise ValueError('task 名与文件名不能为空')
    if scope not in SKILL_SCOPES:
        raise ValueError('未知技能适用入口')
    _skill_path(HARNESS_SKILLS_DIR, file)
    if any(item['task'] == task for item in DEFAULT_TASKS):
        raise ValueError(f'task 已存在（内置）：{task}')
    current = _read_skills_manifest()
    for item in current:
        if item.get('task') == task:
            raise ValueError(f'task 已存在：{task}')
    current.append({'task': task, 'file': file, 'title': title or task, 'desc': desc or '',
                    'enabled': True, 'scope': scope})
    _write_skills_manifest(current)


def update_task(task: str, *, title: str | None = None, desc: str | None = None,
                enabled: bool | None = None, file: str | None = None) -> None:
    """更新 task 的 title/desc/enabled/file。

    用户 task 直接改清单；内置 task 通过在 skills.json 写入覆盖条目实现
    （首次覆盖时新建一条，builtin 标记由 list_tasks 合并时补回）。
    """
    task = str(task or '').strip()
    builtin_default = next((item for item in DEFAULT_TASKS if item['task'] == task), None)
    current = _read_skills_manifest()
    item = next((entry for entry in current if entry.get('task') == task), None)
    if item is None:
        if builtin_default is None:
            raise ValueError(f'未知 task：{task}')
        # 首次覆盖内置：以内置默认值为基底新建用户覆盖条目
        item = {
            'task': task,
            'file': builtin_default['file'],
            'title': builtin_default['title'],
            'desc': builtin_default['desc'],
            'enabled': bool(builtin_default.get('enabled', True)),
        }
        current.append(item)
    if title is not None:
        item['title'] = str(title).strip()
    if desc is not None:
        item['desc'] = str(desc).strip()
    if enabled is not None:
        item['enabled'] = bool(enabled)
    if file is not None:
        _skill_path(HARNESS_SKILLS_DIR, file)
        item['file'] = str(file).strip()
    _write_skills_manifest(current)


def remove_task(task: str, *, delete_file: bool = False) -> None:
    """删除用户级 task；内置 task 仅清除用户覆盖（还原内置默认）。"""
    task = str(task or '').strip()
    current = _read_skills_manifest()
    remaining = [item for item in current if item.get('task') != task]
    _write_skills_manifest(remaining)
    if delete_file:
        referenced_files = {os.path.normcase(item['file']) for item in [*DEFAULT_TASKS, *remaining]}
        for item in current:
            if item.get('task') == task:
                file = item['file']
                if file and os.path.normcase(file) not in referenced_files:
                    try:
                        os.remove(_skill_path(HARNESS_SKILLS_DIR, file))
                    except (OSError, ValueError):
                        pass


def import_task(source_path: str, task: str, title: str = '', desc: str = '', *, scope: str = 'quick_task') -> None:
    """导入并注册任务，分配独立正文，避免覆盖其他入口的同名 Markdown。"""
    src = os.path.abspath(str(source_path or ''))
    if not src.lower().endswith('.md') or not os.path.isfile(src):
        raise ValueError('请选择 .md 技能文件')
    _manifest_payload()
    body = _read_skill(src)
    _ensure_user_dirs()
    filename = f'skill-{uuid.uuid4().hex}.md'
    destination = _skill_path(HARNESS_SKILLS_DIR, filename)
    stream = open(destination, 'x', encoding='utf-8', newline='')
    try:
        with stream:
            stream.write(body)
        add_task(task, filename, title, desc, scope=scope)
    except (OSError, ValueError):
        try:
            os.remove(destination)
        except OSError:
            pass
        raise


def install_skill(source_path: str) -> str:
    """把本地 .md 技能安装到 data/harness/skills/，同名覆盖。"""
    src = os.path.abspath(str(source_path or ''))
    if not src.lower().endswith('.md') or not os.path.isfile(src):
        raise ValueError('请选择 .md 技能文件')
    _manifest_payload()
    _read_skill(src)
    _ensure_user_dirs()
    name = os.path.basename(src)
    dest = _skill_path(HARNESS_SKILLS_DIR, name)
    if os.path.realpath(src) != os.path.realpath(dest):
        shutil.copy2(src, dest)
    return dest


def scan_mybatis_tables(folder: str, limit: int = 80) -> list[str]:
    """从 MyBatis XML 抽表名，不扫描 Java、不建 CodeGraph。"""
    root = os.path.abspath(str(folder or ''))
    if not os.path.isdir(root):
        raise ValueError('目录不存在')
    counts: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in {'.git', 'target', 'node_modules', '.codegraph'}]
        for filename in filenames:
            if not filename.lower().endswith('.xml'):
                continue
            path = os.path.join(dirpath, filename)
            try:
                with open(path, 'r', encoding='utf-8', errors='ignore') as stream:
                    text = stream.read()
            except OSError:
                continue
            if '<mapper' not in text and '<select' not in text.lower():
                continue
            for match in _TABLE_RE.finditer(text):
                name = match.group(1)
                if name.lower() in _SKIP_TABLES:
                    continue
                counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))
    return [name for name, _count in ranked[: max(1, int(limit))]]


def save_project_tables(project_id: str, tables: list[str]) -> str:
    pid = str(project_id or '').strip()
    if not pid:
        raise ValueError('请先选择目标项目配置')
    _ensure_user_dirs()
    folder = os.path.join(HARNESS_PROJECTS_DIR, pid)
    os.makedirs(os.path.join(folder, 'skills'), exist_ok=True)
    base = next((item for item in list_projects() if item.get('id') == pid), {'id': pid, 'name': pid})
    profile = {key: value for key, value in base.items() if not str(key).startswith('_')}
    profile['id'] = pid
    path = os.path.join(folder, 'profile.json')
    if not os.path.isfile(path):
        with open(path, 'w', encoding='utf-8') as stream:
            json.dump(profile, stream, indent=2, ensure_ascii=False)
    tables_path = os.path.join(folder, 'tables.json')
    cleaned = []
    for name in tables:
        text = str(name).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    with open(tables_path, 'w', encoding='utf-8') as stream:
        json.dump(cleaned, stream, indent=2, ensure_ascii=False)
    return tables_path
