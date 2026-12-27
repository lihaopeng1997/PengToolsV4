# -*- coding: utf-8 -*-
"""运维 SSH：连接配置存取 + 流式日志截取（不在远端落临时文件）+ 多机并行。"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import socket
import stat as stat_mod
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Callable

from config import OPS_LOG_SETTINGS_FILE, OPS_SERVERS_FILE, OPS_SSH_KNOWN_HOSTS_FILE, ensure_config_dir
from tools.app_logging import get_logger, log_failure
from tools.secure_store import (
    decrypt_secret,
    encrypt_secret,
    reencrypt_if_weak,
)

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

logger = get_logger(__name__)


DEFAULT_LOG_SETTINGS = {
    'export_dir': '',
    'context_lines': 20,
    'max_workers': 4,
    'timeout_sec': 60,
    'case_insensitive': True,
    'tail_lines': 100,
    'show_remote_browser': True,
    # 日志排查默认进入「多机截取」；记住上次使用的工作区
    'work_mode': 'export',
    # 排障速查预设（仅保存名称、job_key 集合、上下文行数、附加过滤词，不含任何口令）
    'presets': [],
}

# 服务器分类（用户自定义：集成 / 模拟 / 生产 …）
UNCATEGORIZED_ID = 'uncategorized'
DEFAULT_CATEGORY_NAME = '未分类'
SERVER_STORE_VERSION = 2


class OpsSshError(Exception):
    """SSH / 日志导出业务错误。"""


class OpsExportCancelled(OpsSshError):
    """用户主动取消日志导出。"""


class OpsDownloadCancelled(OpsSshError):
    """用户主动取消文件下载。"""


class OpsConnectionCancelled(OpsSshError):
    """用户主动取消 SSH 连接或测试。"""


class _HandleTracker:
    """线程安全跟踪本次任务打开的底层网络/SSH/SFTP 句柄，取消时可毫秒级打断阻塞 I/O。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handles: list[object] = []
        self._closed = False

    def register(self, handle: object) -> None:
        if handle is None:
            return
        should_close = False
        with self._lock:
            if self._closed:
                should_close = True
            elif not any(item is handle for item in self._handles):
                self._handles.append(handle)
        if should_close:
            self._close_one(handle)

    def unregister(self, handle: object) -> None:
        if handle is None:
            return
        with self._lock:
            self._handles = [item for item in self._handles if item is not handle]

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            handles = list(self._handles)
            self._handles.clear()
        for handle in reversed(handles):
            self._close_one(handle)

    @staticmethod
    def _close_one(handle: object) -> None:
        if handle is None:
            return
        try:
            if hasattr(handle, 'get_channel'):
                ch = handle.get_channel()
                if ch is not None and hasattr(ch, 'close'):
                    ch.close()
        except Exception:
            pass
        try:
            if hasattr(handle, 'close'):
                handle.close()
        except Exception:
            pass


def _set_sftp_timeout(sftp, timeout_sec: float = 20.0) -> None:
    """为 Paramiko SFTP 通道设置超时，避免网络闪断或远端目录挂载卡死时无限阻塞。"""
    if sftp is None:
        return
    try:
        ch = sftp.get_channel()
        if ch is not None and hasattr(ch, 'settimeout'):
            ch.settimeout(max(3.0, float(timeout_sec)))
    except Exception:
        pass


def _open_sftp_with_timeout(
    client,
    *,
    timeout_sec: float = 20.0,
    on_handle: Callable[[object], None] | None = None,
):
    """带握手与读写超时的 SFTP 打开封装，防止远端 SFTP 子系统无响应导致永久卡死。"""
    eff_timeout = max(3.0, float(timeout_sec or 20.0))
    transport = None
    try:
        if hasattr(client, 'get_transport'):
            transport = client.get_transport()
    except Exception:
        transport = None
    if (
        paramiko is not None
        and transport is not None
        and isinstance(transport, paramiko.Transport)
        and hasattr(paramiko, 'SFTPClient')
    ):
        chan = transport.open_session(timeout=eff_timeout)
        if chan is None:
            raise OpsSshError('无法打开 SFTP 通道')
        _register_handle(on_handle, chan)
        try:
            chan.settimeout(eff_timeout)
            chan.invoke_subsystem('sftp')
            sftp = paramiko.SFTPClient(chan)
        except Exception:
            try:
                chan.close()
            except Exception:
                pass
            raise
        _register_handle(on_handle, sftp)
        _set_sftp_timeout(sftp, eff_timeout)
        return sftp
    sftp = client.open_sftp()
    _register_handle(on_handle, sftp)
    _set_sftp_timeout(sftp, eff_timeout)
    return sftp


def _ensure_transport_keepalive(client, interval_sec: int = 15) -> None:
    if client is None:
        return
    try:
        transport = client.get_transport() if hasattr(client, 'get_transport') else None
        if transport is not None and hasattr(transport, 'set_keepalive'):
            transport.set_keepalive(int(interval_sec))
    except Exception:
        pass


def _client_transport_active(client) -> bool:
    if client is None:
        return False
    try:
        transport = client.get_transport() if hasattr(client, 'get_transport') else None
        return bool(transport is not None and transport.is_active())
    except Exception:
        return False


def _reserve_unique_local_path(
    target_dir: str,
    filename: str,
    used_paths: set[str] | None = None,
    lock: threading.Lock | None = None,
) -> str:
    """并发批量导出时确保不同任务不会写入同一个本地文件路径（防 Windows 写冲突/互相覆盖）。"""
    base_path = os.path.join(target_dir, filename)
    if used_paths is None:
        return base_path
    stem, ext = os.path.splitext(filename)
    guard = lock if lock is not None else threading.Lock()
    with guard:
        norm = os.path.normcase(os.path.abspath(base_path))
        if norm not in used_paths:
            used_paths.add(norm)
            return base_path
        idx = 2
        while True:
            cand = os.path.join(target_dir, f'{stem}-{idx}{ext}')
            cnorm = os.path.normcase(os.path.abspath(cand))
            if cnorm not in used_paths:
                used_paths.add(cnorm)
                return cand
            idx += 1


_JSON_LOCKS_GUARD = threading.Lock()
_JSON_LOCKS: dict[str, threading.Lock] = {}
_KNOWN_HOSTS_LOCK = threading.Lock()


def _path_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _JSON_LOCKS_GUARD:
        lock = _JSON_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _JSON_LOCKS[key] = lock
        return lock


def paramiko_available() -> bool:
    return paramiko is not None


def _read_json(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
        return data if data is not None else default
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path: str, data) -> None:
    ensure_config_dir()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    lock = _path_lock(path)
    with lock:
        tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
            last_err: OSError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    last_err = None
                    break
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.03 * (attempt + 1))
            if last_err is not None:
                raise last_err
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def _default_categories() -> list[dict]:
    return [
        {'id': UNCATEGORIZED_ID, 'name': DEFAULT_CATEGORY_NAME, 'sort': 0},
    ]


def _normalize_category(item: dict, sort_fallback: int = 0) -> dict | None:
    if not isinstance(item, dict):
        return None
    cid = str(item.get('id') or '').strip() or uuid.uuid4().hex[:10]
    name = str(item.get('name') or '').strip() or DEFAULT_CATEGORY_NAME
    try:
        sort = int(item.get('sort', sort_fallback))
    except (TypeError, ValueError):
        sort = sort_fallback
    return {'id': cid, 'name': name, 'sort': sort}



def _normalize_service(item: dict | None, *, index: int = 0) -> dict | None:
    if not isinstance(item, dict):
        return None
    name = str(item.get('name') or item.get('service') or '').strip()
    log_path = str(item.get('log_path') or item.get('path') or '').strip()
    if not name and not log_path:
        return None
    if not name:
        name = f'服务{index + 1}'
    sid = str(item.get('id') or '').strip() or uuid.uuid4().hex[:10]
    return {
        'id': sid,
        'name': name,
        'log_path': log_path,
        'enabled': bool(item.get('enabled', True)),
    }


def normalize_services(raw, *, default_log_path: str = '') -> list[dict]:
    services: list[dict] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for index, item in enumerate(raw):
            svc = _normalize_service(item, index=index)
            if not svc or svc['id'] in seen:
                continue
            seen.add(svc['id'])
            services.append(svc)
    default_log_path = str(default_log_path or '').strip()
    if not services and default_log_path:
        services.append({
            'id': uuid.uuid4().hex[:10],
            'name': '默认服务',
            'log_path': default_log_path,
            'enabled': True,
        })
    return services


def server_services(server: dict | None, *, only_enabled: bool = False) -> list[dict]:
    server = server or {}
    services = normalize_services(
        server.get('services'),
        default_log_path=str(server.get('default_log_path') or ''),
    )
    if only_enabled:
        services = [
            s for s in services
            if s.get('enabled', True) and str(s.get('log_path') or '').strip()
        ]
    return services


def primary_log_path(server: dict | None) -> str:
    server = server or {}
    path = str(server.get('default_log_path') or '').strip()
    if path:
        return path
    for svc in server_services(server, only_enabled=True):
        p = str(svc.get('log_path') or '').strip()
        if p:
            return p
    for svc in server_services(server, only_enabled=False):
        p = str(svc.get('log_path') or '').strip()
        if p:
            return p
    return ''


def make_job_key(server_id: str, service_id: str) -> str:
    return f'{server_id}::{service_id}'


def build_export_jobs(
    servers: list[dict],
    *,
    selected_keys: set[str] | None = None,
    override_path: str = '',
    override_paths: dict[str, str] | None = None,
) -> list[dict]:
    """构建导出任务列表。

    override_path  : 全局统一路径（所有选中服务器用同一路径）。
    override_paths : 按 job_key 逐项覆盖日志路径（优先级最高），
                     用于批量导出时让用户指定具体日期文件。
    """
    jobs: list[dict] = []
    override_path = str(override_path or '').strip()
    for server in servers or []:
        if not isinstance(server, dict):
            continue
        sid = str(server.get('id') or '')
        if override_path:
            if selected_keys is not None:
                hit = sid in selected_keys or any(str(k).startswith(sid + '::') for k in selected_keys)
                if not hit:
                    continue
            key = make_job_key(sid, '__override__')
            jobs.append({
                'server': server,
                'server_id': sid,
                'service_id': '__override__',
                'service_name': '统一路径',
                'log_path': override_path,
                'job_key': key,
            })
            continue
        for svc in server_services(server, only_enabled=False):
            if not svc.get('enabled', True):
                continue
            path = str(svc.get('log_path') or '').strip()
            if not path:
                continue
            svid = str(svc.get('id') or '')
            key = make_job_key(sid, svid)
            if selected_keys is not None and key not in selected_keys:
                continue
            # 逐项覆盖：用户在导出树里选了具体文件则替换 log_path
            if override_paths:
                ov = str(override_paths.get(key) or '').strip()
                if ov:
                    path = ov
            jobs.append({
                'server': server,
                'server_id': sid,
                'service_id': svid,
                'service_name': str(svc.get('name') or '服务'),
                'log_path': path,
                'job_key': key,
            })
    return jobs


AUTH_PASSWORD = 'password'
AUTH_KEY = 'key'


def server_auth_method(server: dict) -> str:
    """'key' = 私钥登录（指定文件或本机 ~/.ssh / ssh-agent）；其余按密码登录。"""
    return AUTH_KEY if str((server or {}).get('auth_method') or '').strip().lower() == AUTH_KEY else AUTH_PASSWORD


def server_has_credentials(server: dict) -> bool:
    """连接前的本地检查：密钥登录不要求保存密码。"""
    if server_auth_method(server) == AUTH_KEY:
        return True
    return bool(_clean_password(decrypt_secret((server or {}).get('password_token') or '')))


def _normalize_server(item: dict, category_ids: set[str] | None = None) -> dict:
    port = item.get('port', 22)
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 22
    port = max(1, min(65535, port))
    sid = str(item.get('id') or '').strip() or uuid.uuid4().hex[:12]
    password_token = str(item.get('password_token') or '')
    # 若调用方直接给 password，加密后存（DPAPI / Fernet，禁止新 b64）
    if item.get('password') is not None and str(item.get('password')) != '':
        password_token = encrypt_secret(str(item.get('password')))
    else:
        # 统一走升级：reencrypt_if_weak 自己跳过强加密值（返回 None），弱编码/明文才重加密
        upgraded = reencrypt_if_weak(password_token)
        if upgraded:
            password_token = upgraded
    # 分类：优先 category_id，兼容旧字段 group（自由文本分组名）
    category_id = str(item.get('category_id') or '').strip()
    group = str(item.get('group') or '').strip()
    if not category_id:
        category_id = UNCATEGORIZED_ID
    if category_ids is not None and category_id not in category_ids:
        category_id = UNCATEGORIZED_ID
    default_log_path = str(item.get('default_log_path') or '').strip()
    services = normalize_services(item.get('services'), default_log_path=default_log_path)
    if services:
        for svc in services:
            if svc.get('enabled', True) and str(svc.get('log_path') or '').strip():
                default_log_path = str(svc['log_path']).strip()
                break
        else:
            default_log_path = str(services[0].get('log_path') or default_log_path).strip()
    return {
        'id': sid,
        'name': str(item.get('name') or item.get('host') or '未命名').strip() or '未命名',
        'host': str(item.get('host') or '').strip(),
        'port': port,
        'username': str(item.get('username') or '').strip(),
        'password_token': password_token,
        'auth_method': server_auth_method(item),
        'key_path': str(item.get('key_path') or '').strip(),
        'key_passphrase_token': _key_passphrase_token(item),
        'default_log_path': default_log_path,
        'services': services,
        'category_id': category_id,
        # group 保留与分类名同步，兼容旧 UI/导出
        'group': group,
        'enabled': bool(item.get('enabled', True)),
    }


def normalize_server_store(data=None) -> dict:
    """服务器 + 用户自定义分类。兼容 v1 仅 servers 列表、以及 group 文本。"""
    if not isinstance(data, dict):
        data = {}
    raw_servers = data.get('servers') if isinstance(data.get('servers'), list) else []
    raw_cats = data.get('categories') if isinstance(data.get('categories'), list) else []

    categories: list[dict] = []
    seen = set()
    for index, raw in enumerate(raw_cats):
        cat = _normalize_category(raw, sort_fallback=index)
        if not cat or cat['id'] in seen:
            continue
        seen.add(cat['id'])
        categories.append(cat)
    if UNCATEGORIZED_ID not in seen:
        categories.insert(0, {'id': UNCATEGORIZED_ID, 'name': DEFAULT_CATEGORY_NAME, 'sort': 0})
        seen.add(UNCATEGORIZED_ID)

    # 从旧 group 字段迁移为分类
    name_to_id = {c['name']: c['id'] for c in categories}
    for raw in raw_servers:
        if not isinstance(raw, dict):
            continue
        if str(raw.get('category_id') or '').strip():
            continue
        group = str(raw.get('group') or '').strip()
        if not group:
            continue
        if group in name_to_id:
            raw['category_id'] = name_to_id[group]
            continue
        cid = uuid.uuid4().hex[:10]
        categories.append({'id': cid, 'name': group, 'sort': len(categories)})
        name_to_id[group] = cid
        seen.add(cid)
        raw['category_id'] = cid

    cat_ids = {c['id'] for c in categories}
    servers = []
    for raw in raw_servers:
        if not isinstance(raw, dict):
            continue
        server = _normalize_server(raw, category_ids=cat_ids)
        # 同步 group 显示名为分类名
        cat = next((c for c in categories if c['id'] == server['category_id']), None)
        if cat and cat['id'] != UNCATEGORIZED_ID:
            server['group'] = cat['name']
        elif not server.get('group'):
            server['group'] = ''
        servers.append(server)

    categories.sort(key=lambda c: (int(c.get('sort') or 0), c.get('name') or ''))
    return {
        'version': SERVER_STORE_VERSION,
        'categories': categories,
        'servers': servers,
    }


def load_server_store() -> dict:
    data = _read_json(OPS_SERVERS_FILE, {'version': 1, 'servers': [], 'categories': []})
    return normalize_server_store(data)


def load_servers() -> list[dict]:
    return list(load_server_store().get('servers') or [])


def load_categories() -> list[dict]:
    return list(load_server_store().get('categories') or [])


def save_server_store(servers: list[dict] | None = None, categories: list[dict] | None = None) -> dict:
    """保存服务器与分类。未传的一侧从磁盘读取合并，避免互相覆盖。"""
    current = load_server_store()
    if servers is None:
        servers = current.get('servers') or []
    if categories is None:
        categories = current.get('categories') or []
    # 先以传入 categories 建 id 集，再规范化 servers
    cat_ids = set()
    norm_cats = []
    for index, raw in enumerate(categories or []):
        cat = _normalize_category(raw if isinstance(raw, dict) else {}, sort_fallback=index)
        if not cat or cat['id'] in cat_ids:
            continue
        cat_ids.add(cat['id'])
        norm_cats.append(cat)
    if UNCATEGORIZED_ID not in cat_ids:
        norm_cats.insert(0, {'id': UNCATEGORIZED_ID, 'name': DEFAULT_CATEGORY_NAME, 'sort': 0})
        cat_ids.add(UNCATEGORIZED_ID)
    # 名称 → id 映射，便于编辑器按名称新建
    name_to_id = {c['name']: c['id'] for c in norm_cats}
    norm_servers = []
    for raw in servers or []:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        # 允许只传 group 名：自动落入/创建分类
        cid = str(item.get('category_id') or '').strip()
        gname = str(item.get('group') or '').strip()
        if not cid and gname:
            if gname in name_to_id:
                cid = name_to_id[gname]
            else:
                cid = uuid.uuid4().hex[:10]
                cat = {'id': cid, 'name': gname, 'sort': len(norm_cats)}
                norm_cats.append(cat)
                name_to_id[gname] = cid
                cat_ids.add(cid)
            item['category_id'] = cid
        server = _normalize_server(item, category_ids=cat_ids)
        cat = next((c for c in norm_cats if c['id'] == server['category_id']), None)
        if cat and cat['id'] != UNCATEGORIZED_ID:
            server['group'] = cat['name']
        norm_servers.append(server)
    norm_cats.sort(key=lambda c: (int(c.get('sort') or 0), c.get('name') or ''))
    payload = {
        'version': SERVER_STORE_VERSION,
        'categories': norm_cats,
        'servers': norm_servers,
    }
    _write_json(OPS_SERVERS_FILE, payload)
    return payload


def save_servers(servers: list[dict]) -> None:
    """兼容旧调用：只更新服务器列表，保留已有分类。"""
    save_server_store(servers=servers, categories=None)


def save_categories(categories: list[dict]) -> None:
    save_server_store(servers=None, categories=categories)


def category_name_map(categories: list[dict] | None = None) -> dict[str, str]:
    cats = categories if categories is not None else load_categories()
    return {c.get('id'): c.get('name') or DEFAULT_CATEGORY_NAME for c in (cats or [])}


def ensure_category(categories: list[dict], name: str) -> tuple[list[dict], str]:
    """按名称确保分类存在，返回 (categories, category_id)。"""
    name = (name or '').strip()
    if not name or name == DEFAULT_CATEGORY_NAME:
        return list(categories or _default_categories()), UNCATEGORIZED_ID
    cats = list(categories or _default_categories())
    for c in cats:
        if c.get('name') == name:
            return cats, c.get('id') or UNCATEGORIZED_ID
    cid = uuid.uuid4().hex[:10]
    cats.append({'id': cid, 'name': name, 'sort': len(cats)})
    return cats, cid


def delete_category(categories: list[dict], servers: list[dict], category_id: str) -> tuple[list[dict], list[dict]]:
    """删除分类并把其下服务器归入未分类。不可删未分类。"""
    if category_id == UNCATEGORIZED_ID:
        return list(categories or []), list(servers or [])
    cats = [c for c in (categories or []) if c.get('id') != category_id]
    if not any(c.get('id') == UNCATEGORIZED_ID for c in cats):
        cats.insert(0, {'id': UNCATEGORIZED_ID, 'name': DEFAULT_CATEGORY_NAME, 'sort': 0})
    fixed = []
    for s in servers or []:
        item = dict(s)
        if item.get('category_id') == category_id:
            item['category_id'] = UNCATEGORIZED_ID
            item['group'] = ''
        fixed.append(item)
    return cats, fixed


_CLONE_SUFFIX_RE = re.compile(r'\s*\((?:副本|Copy)(?:\s+\d+)?\)\s*$', re.IGNORECASE)


def clone_server_config(
    server: dict,
    *,
    existing_names=(),
    name_suffix: str = '副本',
    generate_id: bool = False,
) -> dict:
    """深拷贝一条服务器配置作为新连接草稿或副本（生成新服务 ID，不解密不暴露明文密码）。"""
    src = dict(server or {})
    base_name = str(src.get('name') or src.get('host') or '未命名').strip() or '未命名'
    base_name = _CLONE_SUFFIX_RE.sub('', base_name).strip() or base_name
    suffix = str(name_suffix or '副本').strip() or '副本'
    taken = {str(n or '').strip().casefold() for n in (existing_names or ()) if str(n or '').strip()}
    candidate = f'{base_name} ({suffix})'
    idx = 2
    while candidate.casefold() in taken:
        candidate = f'{base_name} ({suffix} {idx})'
        idx += 1

    cloned_services: list[dict] = []
    for svc in server_services(src, only_enabled=False):
        cloned_services.append({
            'id': uuid.uuid4().hex[:10],
            'name': str(svc.get('name') or '').strip(),
            'log_path': str(svc.get('log_path') or '').strip(),
            'enabled': bool(svc.get('enabled', True)),
        })

    cloned = {
        'id': uuid.uuid4().hex[:12] if generate_id else '',
        'name': candidate,
        'host': str(src.get('host') or '').strip(),
        'port': int(src.get('port') or 22),
        'username': str(src.get('username') or '').strip(),
        'password_token': str(src.get('password_token') or ''),
        'auth_method': server_auth_method(src),
        'key_path': str(src.get('key_path') or '').strip(),
        'key_passphrase_token': str(src.get('key_passphrase_token') or ''),
        'default_log_path': str(src.get('default_log_path') or '').strip(),
        'services': cloned_services,
        'category_id': str(src.get('category_id') or UNCATEGORIZED_ID),
        'group': str(src.get('group') or '').strip(),
        'enabled': bool(src.get('enabled', True)),
    }
    return cloned


def format_ssh_command(server: dict) -> str:
    """生成可直接粘贴到终端的安全 SSH 连接命令（绝不包含密码或私钥口令）。"""
    src = server or {}
    host = str(src.get('host') or '').strip()
    if not host:
        return ''
    user = str(src.get('username') or '').strip()
    try:
        port = int(src.get('port') or 22)
    except (TypeError, ValueError):
        port = 22
    parts = ['ssh']
    if server_auth_method(src) == AUTH_KEY:
        key_path = str(src.get('key_path') or '').strip()
        if key_path:
            quoted = f'"{key_path}"' if any(ch.isspace() for ch in key_path) else key_path
            parts.extend(['-i', quoted])
    if port != 22:
        parts.extend(['-p', str(port)])
    parts.append(f'{user}@{host}' if user else host)
    return ' '.join(parts)


def normalize_log_presets(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    presets: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()[:60]
        if not name:
            continue
        pid = str(item.get('id') or '').strip() or uuid.uuid4().hex[:10]
        if pid in seen:
            continue
        seen.add(pid)
        raw_keys = item.get('selected_keys') if isinstance(item.get('selected_keys'), list) else []
        keys = [str(k).strip() for k in raw_keys if str(k).strip()]
        try:
            ctx = max(0, min(200, int(item.get('context_lines', 20))))
        except (TypeError, ValueError):
            ctx = 20
        presets.append({
            'id': pid,
            'name': name,
            'selected_keys': keys,
            'context_lines': ctx,
            'extra_keywords': str(item.get('extra_keywords') or '').strip()[:120],
        })
    return presets


def load_log_settings(path: str | None = None) -> dict:
    target = path or OPS_LOG_SETTINGS_FILE
    data = _read_json(target, {})
    if not isinstance(data, dict):
        data = {}
    result = dict(DEFAULT_LOG_SETTINGS)
    result.update({k: data[k] for k in DEFAULT_LOG_SETTINGS if k in data})
    if result.get('work_mode') not in ('export', 'session'):
        result['work_mode'] = 'export'
    try:
        result['context_lines'] = max(0, min(200, int(result['context_lines'])))
    except (TypeError, ValueError):
        result['context_lines'] = 20
    try:
        result['max_workers'] = max(1, min(16, int(result['max_workers'])))
    except (TypeError, ValueError):
        result['max_workers'] = 4
    try:
        result['timeout_sec'] = max(5, min(600, int(result['timeout_sec'])))
    except (TypeError, ValueError):
        result['timeout_sec'] = 60
    result['case_insensitive'] = bool(result.get('case_insensitive', True))
    result['export_dir'] = str(result.get('export_dir') or '').strip()
    try:
        result['tail_lines'] = max(20, min(5000, int(result.get('tail_lines') or 100)))
    except (TypeError, ValueError):
        result['tail_lines'] = 100
    result['show_remote_browser'] = bool(result.get('show_remote_browser', True))
    result['presets'] = normalize_log_presets(result.get('presets'))
    return result


def save_log_settings(settings: dict, path: str | None = None) -> None:
    target = path or OPS_LOG_SETTINGS_FILE
    current = load_log_settings(target)
    if isinstance(settings, dict):
        current.update(settings)
    try:
        current['context_lines'] = max(0, min(200, int(current['context_lines'])))
    except (TypeError, ValueError):
        current['context_lines'] = 20
    try:
        current['max_workers'] = max(1, min(16, int(current['max_workers'])))
    except (TypeError, ValueError):
        current['max_workers'] = 4
    try:
        current['timeout_sec'] = max(5, min(600, int(current['timeout_sec'])))
    except (TypeError, ValueError):
        current['timeout_sec'] = 60
    current['case_insensitive'] = bool(current.get('case_insensitive', True))
    current['export_dir'] = str(current.get('export_dir') or '').strip()
    try:
        current['tail_lines'] = max(20, min(5000, int(current.get('tail_lines') or 100)))
    except (TypeError, ValueError):
        current['tail_lines'] = 100
    current['show_remote_browser'] = bool(current.get('show_remote_browser', False))
    current['presets'] = normalize_log_presets(current.get('presets'))
    payload = {k: current.get(k, DEFAULT_LOG_SETTINGS[k]) for k in DEFAULT_LOG_SETTINGS}
    if path is not None:
        os.makedirs(os.path.dirname(os.path.abspath(target)) or '.', exist_ok=True)
        tmp = target + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    else:
        _write_json(target, payload)


def upsert_log_preset(
    name: str,
    selected_keys: list[str] | set[str],
    *,
    context_lines: int = 20,
    extra_keywords: str = '',
    preset_id: str = '',
    path: str | None = None,
) -> list[dict]:
    clean_name = str(name or '').strip()[:60]
    if not clean_name:
        raise OpsSshError('请输入排障预设名称')
    keys = sorted({str(k).strip() for k in (selected_keys or []) if str(k).strip()})
    if not keys:
        raise OpsSshError('请先在左侧至少勾选一个服务日志路径')
    settings = load_log_settings(path)
    presets = list(settings.get('presets') or [])
    pid = str(preset_id or '').strip() or uuid.uuid4().hex[:10]
    entry = {
        'id': pid,
        'name': clean_name,
        'selected_keys': keys,
        'context_lines': max(0, min(200, int(context_lines or 20))),
        'extra_keywords': str(extra_keywords or '').strip()[:120],
    }
    replaced = False
    for idx, existing in enumerate(presets):
        if existing.get('id') == pid or existing.get('name') == clean_name:
            entry['id'] = str(existing.get('id') or pid)
            presets[idx] = entry
            replaced = True
            break
    if not replaced:
        presets.insert(0, entry)
    settings['presets'] = presets
    save_log_settings(settings, path=path)
    return normalize_log_presets(presets)


def delete_log_preset(preset_id: str, *, path: str | None = None) -> list[dict]:
    settings = load_log_settings(path)
    presets = [p for p in (settings.get('presets') or []) if p.get('id') != preset_id]
    settings['presets'] = presets
    save_log_settings(settings, path=path)
    return normalize_log_presets(presets)


def split_extra_keywords(text: str) -> list[str]:
    """关键字列表：支持换行、中英文逗号、分号分隔（兼容旧「也包含」字段）。"""
    raw = str(text or '').strip()
    if not raw:
        return []
    parts = re.split(r'[\n,，;；]+', raw)
    result = []
    seen = set()
    for part in parts:
        kw = part.strip()
        if not kw or kw in seen:
            continue
        seen.add(kw)
        result.append(kw)
    return result


def parse_keywords(text: str) -> tuple[str, list[str]]:
    """统一关键字字段：逗号/分号/换行分隔；第一个为主关键字，其余为附加 AND 条件。"""
    items = split_extra_keywords(text)
    if not items:
        return '', []
    return items[0], items[1:]


def _needs_ignore_case(keyword: str, *, case_insensitive: bool) -> bool:
    """仅当忽略大小写且关键字包含有大小写区分的字符时才加 -i，避免纯中文/数字触发逐字节大小写折叠。"""
    if not case_insensitive:
        return False
    return any(ch.lower() != ch.upper() for ch in keyword)


def _can_use_c_locale(keyword: str, *, case_insensitive: bool) -> bool:
    """UTF-8 中多字节字符字节均 >=0x80，不会与 ASCII 大小写冲突；无非 ASCII 大小写字母时可安全启用 LC_ALL=C 提速。"""
    if not case_insensitive:
        return True
    return all(ord(ch) < 128 or ch.lower() == ch.upper() for ch in keyword)


def _format_grep_stage(
    keyword: str,
    *,
    case_insensitive: bool,
    with_line_numbers: bool = False,
    context_lines: int = 0,
    target_path: str = '',
    raw_pattern_expr: str = '',
) -> str:
    """构造单段高速只读 grep 命令（固定字符串 -F + 按需 LC_ALL=C / -i）。"""
    need_i = _needs_ignore_case(keyword, case_insensitive=case_insensitive)
    use_c = True if raw_pattern_expr else _can_use_c_locale(keyword, case_insensitive=need_i)
    prefix = 'LC_ALL=C ' if use_c else ''
    flags = ['-a', '-F']
    if with_line_numbers:
        flags.append('-n')
    if need_i:
        flags.append('-i')
    if context_lines > 0:
        flags.extend(['-C', str(context_lines)])
    pattern_arg = raw_pattern_expr or shlex.quote(keyword)
    cmd = f"{prefix}grep {' '.join(flags)} -- {pattern_arg}"
    if target_path:
        cmd += f' {shlex.quote(target_path)}'
    return cmd


def build_remote_grep_command(
    log_path: str,
    keyword: str,
    extra_keywords: list[str] | None = None,
    *,
    context_lines: int = 20,
    case_insensitive: bool = True,
    encoding: str = 'auto',
) -> str:
    """构造远端只读 grep 管道。结果走 stdout，不写远端文件。"""
    path = str(log_path or '').strip()
    primary = str(keyword or '').strip()
    if not path:
        raise OpsSshError('请填写日志路径')
    if not primary:
        raise OpsSshError('请填写关键字')
    if any(ch in path for ch in ('\n', '\r', '\x00')):
        raise OpsSshError('日志路径含非法字符')
    extras = [str(x).strip() for x in (extra_keywords or []) if str(x).strip()]
    for kw in [primary, *extras]:
        if any(ch in kw for ch in ('\n', '\r', '\x00')):
            raise OpsSshError('关键字不能包含换行')
    try:
        ctx = max(0, min(200, int(context_lines)))
    except (TypeError, ValueError):
        ctx = 20
    q_primary = shlex.quote(primary)
    extra_pipe = ''.join(
        ' | ' + _format_grep_stage(extra, case_insensitive=case_insensitive)
        for extra in extras
    )
    # grep -a -F + LC_ALL=C：按固定字符串二进制快速扫描，大日志速度较 UTF-8 正则 grep -i 提升一个量级
    utf8_cmd = _format_grep_stage(
        primary,
        case_insensitive=case_insensitive,
        with_line_numbers=True,
        context_lines=ctx,
        target_path=path,
    ) + extra_pipe
    has_non_ascii = any(ord(ch) > 127 for kw in (primary, *extras) for ch in kw)
    enc = str(encoding or 'auto').strip().lower()
    # GB18030 分支只转码几十字节的关键字并用 LC_ALL=C grep -F 直扫原文件，最后仅对命中片段做 iconv，避免整文件 GB18030 转码卡死超时
    gbk_grep = _format_grep_stage(
        primary,
        case_insensitive=case_insensitive,
        with_line_numbers=True,
        context_lines=ctx,
        target_path=path,
        raw_pattern_expr='"$__pt_kw"',
    )
    gbk_cmd = (
        f"__pt_kw=$(printf '%s' {q_primary} | iconv -f UTF-8 -t GB18030 2>/dev/null); "
        f'[ -n "$__pt_kw" ] && {gbk_grep} | iconv -f GB18030 -t UTF-8//IGNORE{extra_pipe}'
    )
    if enc in ('gbk', 'gb18030'):
        return gbk_cmd
    if enc == 'auto' and has_non_ascii:
        # BUG-017: UTF-8 优先快速命中；若无命中（exit 1）且远端支持 iconv，按 GB18030 关键字直扫再转码输出。
        return (
            f'{utf8_cmd} || {{ rc=$?; '
            f'if [ "$rc" -eq 1 ] && command -v iconv >/dev/null 2>&1; then {gbk_cmd}; else exit "$rc"; fi; }}'
        )
    return utf8_cmd


def _safe_filename_part(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r'[^\w.\-]+', '_', str(text or ''), flags=re.UNICODE).strip('._')
    if not cleaned:
        cleaned = 'host'
    return cleaned[:limit]


def local_export_filename(
    server: dict,
    keyword: str = '',
    *,
    service_name: str = '',
    log_path: str = '',
) -> str:
    """导出文件名：{ip}-{服务名}.log（关键字作为父目录，不写进文件名）。"""
    host = str(server.get('host') or server.get('name') or 'server').strip()
    # IP/主机名保留点号，去掉其它危险字符
    host = re.sub(r'[^\w.\-]+', '_', host, flags=re.UNICODE).strip('._') or 'host'
    if len(host) > 64:
        host = host[:64]
    svc = _safe_filename_part(service_name or '', 32)
    if not svc and log_path:
        base = os.path.basename(str(log_path).rstrip('/\\')) or 'log'
        # 去掉扩展名作服务名兜底
        if base.lower().endswith('.log'):
            base = base[:-4]
        svc = _safe_filename_part(base, 32)
    if not svc:
        svc = 'log'
    return f'{host}-{svc}.log'


def export_keyword_dir(export_dir: str, keyword: str) -> str:
    """在导出根目录下按主关键字建子目录。"""
    root = str(export_dir or '').strip()
    if not root:
        raise OpsSshError('请配置本地导出目录')
    folder_name = _safe_filename_part(keyword or 'export', 48) or 'export'
    path = os.path.join(root, folder_name)
    os.makedirs(path, exist_ok=True)
    return path


_EXTRA_REMOTE_FILE_EXTS = (
    '.err', '.nohup', '.xml', '.json', '.csv', '.gz', '.zip',
    '.tar', '.tgz', '.yaml', '.yml', '.conf', '.cfg', '.properties',
)


def looks_like_remote_file_path(path: str) -> bool:
    """粗判是否像具体日志文件（而非带版本号的目录名，如 app-v1.2）。"""
    p = str(path or '').rstrip('/\\')
    if not p:
        return False
    name = p.rsplit('/', 1)[-1]
    if not name or name in ('.', '..'):
        return False
    lower = name.lower()
    return _looks_like_log_file(name) or lower.endswith(_EXTRA_REMOTE_FILE_EXTS)


def _stat_remote_file_size(
    client,
    path: str,
    *,
    timeout_sec: float = 10.0,
    on_handle: Callable[[object], None] | None = None,
) -> int:
    """尽力获取远端文件字节数（带超时保护，失败返回 0，不阻断主流程）。"""
    if client is None or not path:
        return 0
    sftp = None
    try:
        sftp = _open_sftp_with_timeout(client, timeout_sec=timeout_sec, on_handle=on_handle)
        st = sftp.stat(path)
        mode = int(getattr(st, 'st_mode', 0) or 0)
        if stat_mod.S_ISDIR(mode):
            return 0
        return max(0, int(getattr(st, 'st_size', 0) or 0))
    except Exception:
        return 0
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass


def _resolve_remote_log_file_with_size(
    client,
    path: str,
    *,
    timeout_sec: float = 20.0,
    on_handle: Callable[[object], None] | None = None,
) -> tuple[str, int]:
    """将目录或模糊路径解析为 (具体日志文件, 字节大小)。"""
    remote = str(path or '').strip()
    if not remote:
        raise OpsSshError('日志路径为空')
    files = list_remote_log_files(client, remote, timeout_sec=timeout_sec, on_handle=on_handle)
    if not files:
        raise OpsSshError(f'路径下没有可导出的日志文件：{remote}')
    first = files[0]
    return str(first.get('path') or remote), max(0, int(first.get('size') or 0))


def _compute_extract_timeouts(
    base_timeout: int,
    remote_size: int = 0,
    total_timeout_sec: int | None = None,
) -> tuple[int, int]:
    """计算 (静默读取超时, 总导出时长上限)。大文件自动按文件体积放宽静默扫描超时。"""
    base = max(5, min(600, int(base_timeout or DEFAULT_LOG_SETTINGS['timeout_sec'])))
    read_timeout = base
    if remote_size > 100 * 1024 * 1024:
        size_mb = remote_size / (1024 * 1024)
        adaptive = int(size_mb / 12.0) + 30
        read_timeout = min(600, max(base, adaptive))
    if total_timeout_sec is None:
        total_cap = min(1800, max(read_timeout * 2, base * 4, 240))
    else:
        total_cap = max(read_timeout, int(total_timeout_sec))
    return read_timeout, total_cap


def resolve_remote_log_file(client, path: str) -> str:
    """将目录或模糊路径解析为具体日志文件（目录取最新 .log）。"""
    resolved, _size = _resolve_remote_log_file_with_size(client, path)
    return resolved


def extract_log_from_server(
    server: dict,
    *,
    log_path: str,
    keyword: str,
    extra_keywords: list[str] | None = None,
    context_lines: int = 20,
    case_insensitive: bool = True,
    export_dir: str,
    timeout_sec: int = 60,
    password_override: str | None = None,
    service_name: str = '',
    service_id: str = '',
    cancel_event: threading.Event | None = None,
    total_timeout_sec: int | None = None,
    file_size: int = 0,
    on_progress: Callable[[dict], None] | None = None,
    on_handle: Callable[[object], None] | None = None,
    shared_client=None,
    reserved_local_paths: set[str] | None = None,
    local_path_lock: threading.Lock | None = None,
) -> dict:
    """连接单机，流式截取日志到本地。返回结果字典（可 JSON 化）。"""
    if not paramiko_available():
        raise OpsSshError('未安装 paramiko，请执行: pip install paramiko')

    def _check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise OpsExportCancelled('已取消导出')

    _check_cancelled()

    host = str(server.get('host') or '').strip()
    username = str(server.get('username') or '').strip()
    if not host or not username:
        raise OpsSshError('服务器主机或用户名为空')

    path = str(log_path or primary_log_path(server) or '').strip()
    if not path:
        raise OpsSshError('日志路径为空')

    if shared_client is None and not password_override and not server_has_credentials(server):
        raise OpsSshError('密码为空，请编辑服务器并重新输入密码（或改用密钥登录）')

    export_dir = str(export_dir or '').strip()
    if not export_dir:
        raise OpsSshError('请配置本地导出目录')
    # 关键字子目录：export_dir/关键字/ip-服务.log
    try:
        target_dir = export_keyword_dir(export_dir, keyword)
    except OpsSshError:
        raise
    except Exception as exc:
        raise OpsSshError(f'无法创建导出目录：{exc}') from exc

    timeout = max(5, min(600, int(timeout_sec or DEFAULT_LOG_SETTINGS['timeout_sec'])))
    connect_timeout = min(timeout, 45)
    remote_size = max(0, int(file_size or 0))
    read_timeout, total_cap = _compute_extract_timeouts(
        timeout, remote_size=remote_size, total_timeout_sec=total_timeout_sec,
    )
    started = datetime.now().isoformat(timespec='seconds')
    run_start = time.monotonic()
    last_progress_at = 0.0
    local_path = ''
    total = 0
    line_count = 0
    client = shared_client
    owns_client = shared_client is None
    channel = None

    def _emit_progress(phase: str, *, force: bool = False) -> None:
        nonlocal last_progress_at
        if on_progress is None:
            return
        now_t = time.monotonic()
        if not force and (now_t - last_progress_at) < 0.35:
            return
        last_progress_at = now_t
        try:
            on_progress({
                'phase': phase,
                'server_id': server.get('id'),
                'server_name': server.get('name'),
                'service_id': service_id or '',
                'service_name': service_name or '',
                'log_path': path,
                'remote_size': remote_size,
                'bytes': total,
                'line_count': line_count,
                'elapsed_sec': round(max(0.0, now_t - run_start), 1),
                'read_timeout': read_timeout,
            })
        except Exception:
            pass

    def _cleanup_empty_file(bytes_written: int) -> None:
        if local_path and bytes_written == 0:
            try:
                if os.path.isfile(local_path):
                    os.remove(local_path)
            except OSError:
                pass

    try:
        _check_cancelled()
        if client is None:
            _emit_progress('connecting', force=True)
            # 与会话连接共用：密码 / keyboard-interactive / 私钥（含密码被禁用时的自动回退）
            try:
                client = open_ssh_client(
                    server,
                    password_override=password_override,
                    timeout_sec=connect_timeout,
                    cancel_event=cancel_event,
                    on_handle=on_handle,
                )
            except OpsConnectionCancelled as exc:
                raise OpsExportCancelled('已取消导出') from exc
        _ensure_transport_keepalive(client, 15)
        _check_cancelled()
        _emit_progress('resolving', force=True)
        # 仅当路径不是明确日志文件时，才作为目录列取最新 .log，避免对大文件做多余目录枚举
        if not looks_like_remote_file_path(path):
            path, resolved_size = _resolve_remote_log_file_with_size(
                client,
                path,
                timeout_sec=min(20.0, float(connect_timeout)),
                on_handle=on_handle,
            )
            if resolved_size > 0:
                remote_size = resolved_size
        elif remote_size <= 0:
            remote_size = _stat_remote_file_size(
                client,
                path,
                timeout_sec=min(10.0, float(connect_timeout)),
                on_handle=on_handle,
            )
        read_timeout, total_cap = _compute_extract_timeouts(
            timeout, remote_size=remote_size, total_timeout_sec=total_timeout_sec,
        )
        _check_cancelled()
        base_filename = local_export_filename(
            server, keyword, service_name=service_name, log_path=path,
        )
        local_path = _reserve_unique_local_path(
            target_dir,
            base_filename,
            used_paths=reserved_local_paths,
            lock=local_path_lock,
        )
        remote_cmd = build_remote_grep_command(
            path,
            keyword,
            extra_keywords,
            context_lines=context_lines,
            case_insensitive=case_insensitive,
        )
        # get_pty=False：二进制流更干净；超时靠 channel
        stdin, stdout, stderr = client.exec_command(remote_cmd, timeout=connect_timeout)
        try:
            stdin.close()
        except Exception:
            pass
        channel = stdout.channel
        _register_handle(on_handle, channel)
        channel.settimeout(min(0.5, float(read_timeout)))
        header = (
            f'# PengTools log extract\n'
            f'# host={host} name={server.get("name")}\n'
            f'# service={service_name or ""}\n'
            f'# path={path}\n'
            f'# keyword={keyword}\n'
            f'# extra={",".join(extra_keywords or [])}\n'
            f'# context={context_lines}\n'
            f'# remote_cmd={remote_cmd}\n'
            f'# started={started}\n'
            f'# note=streamed via SSH stdout; no temp file on server\n'
            f'# ----\n'
        ).encode('utf-8')

        import codecs
        decoder = codecs.getincrementaldecoder('utf-8')(errors='strict')
        using_gbk = False
        err_chunks: list[bytes] = []
        err_total = 0
        total = 0
        line_count = 0
        has_non_ws = False
        truncated_cap = False
        truncated_reason = ''
        eof_since: float | None = None
        max_bytes = 64 * 1024 * 1024  # 单机 64MB 流式落盘上限，零内存堆积
        now_mono = time.monotonic()
        idle_deadline = now_mono + read_timeout
        total_deadline = now_mono + total_cap
        _emit_progress('scanning', force=True)

        def _decode_piece(raw_bytes: bytes, final: bool = False) -> str:
            nonlocal decoder, using_gbk
            if not raw_bytes and not final:
                return ''
            if not using_gbk:
                try:
                    return decoder.decode(raw_bytes, final=final)
                except UnicodeDecodeError:
                    using_gbk = True
                    decoder = codecs.getincrementaldecoder('gb18030')(errors='replace')
                    return decoder.decode(raw_bytes, final=final)
            return decoder.decode(raw_bytes, final=final)

        def _close_channel() -> None:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    pass

        def _timeout_error_message() -> str:
            if remote_size > 100 * 1024 * 1024:
                return (
                    f'读取超时（{read_timeout}s，文件约 {_format_size(remote_size)}，'
                    '可在「更多操作 → 截取设置」调大超时或使用更精准关键字）'
                )
            return f'读取超时（{read_timeout}s）'

        with open(local_path, 'wb') as stream:
            stream.write(header)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _close_channel()
                    break
                if time.monotonic() >= total_deadline:
                    truncated_cap = True
                    truncated_reason = 'time'
                    stream.write(f'\n...[truncated: total export time exceeded {total_cap}s]...\n'.encode('utf-8'))
                    _close_channel()
                    break
                drained_any = False
                while channel.recv_ready():
                    if cancel_event is not None and cancel_event.is_set():
                        _close_channel()
                        break
                    piece = channel.recv(65536)
                    if not piece:
                        break
                    drained_any = True
                    eof_since = None
                    idle_deadline = time.monotonic() + read_timeout
                    total += len(piece)
                    text_piece = _decode_piece(piece, final=False)
                    if text_piece:
                        line_count += text_piece.count('\n')
                        if not has_non_ws and text_piece.strip():
                            has_non_ws = True
                        stream.write(text_piece.encode('utf-8'))
                    _emit_progress('receiving')
                    if total >= max_bytes:
                        truncated_cap = True
                        truncated_reason = 'size'
                        stream.write(b'\n...[truncated: output exceeded 64MB]...\n')
                        break
                    if time.monotonic() >= total_deadline:
                        truncated_cap = True
                        truncated_reason = 'time'
                        stream.write(f'\n...[truncated: total export time exceeded {total_cap}s]...\n'.encode('utf-8'))
                        break
                if cancel_event is not None and cancel_event.is_set():
                    _close_channel()
                    break
                while channel.recv_stderr_ready():
                    ep = channel.recv_stderr(65536)
                    if not ep:
                        break
                    drained_any = True
                    idle_deadline = time.monotonic() + read_timeout
                    if err_total < 8192:
                        err_chunks.append(ep[: 8192 - err_total])
                        err_total += len(ep)
                if truncated_cap:
                    _close_channel()
                    break
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if channel.closed and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if not drained_any:
                    if time.monotonic() >= idle_deadline:
                        _close_channel()
                        raise OpsSshError(_timeout_error_message())
                    try:
                        piece = channel.recv(65536)
                        if piece:
                            eof_since = None
                            idle_deadline = time.monotonic() + read_timeout
                            total += len(piece)
                            text_piece = _decode_piece(piece, final=False)
                            if text_piece:
                                line_count += text_piece.count('\n')
                                if not has_non_ws and text_piece.strip():
                                    has_non_ws = True
                                stream.write(text_piece.encode('utf-8'))
                            _emit_progress('receiving')
                            if total >= max_bytes:
                                truncated_cap = True
                                truncated_reason = 'size'
                                stream.write(b'\n...[truncated: output exceeded 64MB]...\n')
                                _close_channel()
                                break
                        elif channel.closed or channel.exit_status_ready():
                            break
                        else:
                            # stdout 已到 EOF 但退出码迟迟未返回时，最多等 5s 即收尾防卡死
                            now_eof = time.monotonic()
                            if eof_since is None:
                                eof_since = now_eof
                            elif (now_eof - eof_since) >= 5.0:
                                _close_channel()
                                break
                            time.sleep(0.05)
                    except socket.timeout:
                        if cancel_event is not None and cancel_event.is_set():
                            _close_channel()
                            break
                        if channel.exit_status_ready() or channel.closed:
                            break
                        active_transport = client.get_transport()
                        if (
                            active_transport is not None
                            and not active_transport.is_active()
                            and not channel.recv_ready()
                            and not channel.recv_stderr_ready()
                        ):
                            _close_channel()
                            raise OpsSshError('SSH 连接已中断')
                        if time.monotonic() >= idle_deadline:
                            _close_channel()
                            raise OpsSshError(_timeout_error_message())
                        _emit_progress('receiving' if total > 0 else 'scanning')
            if cancel_event is not None and cancel_event.is_set():
                stream.flush()
            else:
                tail_text = _decode_piece(b'', final=True)
                if tail_text:
                    line_count += tail_text.count('\n')
                    if not has_non_ws and tail_text.strip():
                        has_non_ws = True
                    stream.write(tail_text.encode('utf-8'))

        if cancel_event is not None and cancel_event.is_set():
            _cleanup_empty_file(total)
            raise OpsExportCancelled('已取消导出')

        exit_status = 0
        if not truncated_cap and channel.exit_status_ready():
            try:
                exit_status = channel.recv_exit_status()
            except Exception:
                exit_status = 0
        err_text = b''.join(err_chunks).decode('utf-8', errors='replace').strip()

        if not has_non_ws:
            line_count = 0
        elif line_count == 0:
            line_count = 1
        # grep 无命中通常 exit 1，仍算成功（0 行）
        if exit_status not in (0, 1) and total == 0:
            _cleanup_empty_file(total)
            detail = err_text or f'远端退出码 {exit_status}'
            raise OpsSshError(detail[:500])

        if truncated_cap and truncated_reason == 'size':
            msg_text = f'已导出 {line_count} 行（达 64MB 上限已截断）'
        elif truncated_cap and truncated_reason == 'time':
            msg_text = f'已导出 {line_count} 行（达总时长上限 {total_cap}s 已截断）'
        elif line_count == 0:
            msg_text = '无命中'
        else:
            msg_text = f'已导出 {line_count} 行'

        return {
            'ok': True,
            'server_id': server.get('id'),
            'server_name': server.get('name'),
            'service_id': service_id or '',
            'service_name': service_name or '',
            'log_path': path,
            'host': host,
            'local_path': local_path,
            'line_count': line_count,
            'bytes': total,
            'remote_size': remote_size,
            'truncated': truncated_cap,
            'truncated_reason': truncated_reason,
            'elapsed_sec': round(max(0.0, time.monotonic() - run_start), 1),
            'exit_status': exit_status,
            'message': msg_text,
            'stderr': err_text[:300] if err_text else '',
        }
    except OpsSshError:
        _cleanup_empty_file(total)
        if cancel_event is not None and cancel_event.is_set():
            raise OpsExportCancelled('已取消导出')
        raise
    except Exception as exc:
        _cleanup_empty_file(total)
        if cancel_event is not None and cancel_event.is_set():
            raise OpsExportCancelled('已取消导出') from exc
        raise OpsSshError(str(exc) or exc.__class__.__name__) from exc
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        if owns_client:
            close_ssh_client(client)


def extract_logs_parallel(
    servers: list[dict] | None = None,
    *,
    jobs: list[dict] | None = None,
    log_path: str = '',
    keyword: str,
    extra_keywords: list[str] | None = None,
    context_lines: int = 20,
    case_insensitive: bool = True,
    export_dir: str,
    timeout_sec: int = 60,
    max_workers: int = 4,
    on_result: Callable[[dict], None] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    selected_keys: set[str] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict]:
    """多机 × 多服务路径并行导出：不同主机并行、同机复用 SSH 连接、支持取消即时打断阻塞。"""
    if jobs is None:
        jobs = build_export_jobs(
            list(servers or []),
            selected_keys=selected_keys,
            override_path=log_path,
        )
    if not jobs:
        return []
    workers = max(1, min(16, int(max_workers or 4)))
    timeout = max(5, min(600, int(timeout_sec or DEFAULT_LOG_SETTINGS['timeout_sec'])))
    connect_timeout = min(timeout, 45)
    results: list[dict] = []
    results_lock = threading.Lock()
    reported_keys: set[str] = set()
    used_local_paths: set[str] = set()
    local_path_lock = threading.Lock()
    tracker = _HandleTracker()
    done_event = threading.Event()

    watcher_thread = None
    if cancel_event is not None:
        def _watch_cancel() -> None:
            while not done_event.is_set():
                if cancel_event.wait(0.1):
                    tracker.close_all()
                    return

        watcher_thread = threading.Thread(
            target=_watch_cancel,
            name='ops-ssh-cancel-watch',
            daemon=True,
        )
        watcher_thread.start()

    def _emit_result_once(item: dict) -> None:
        jk = str(item.get('job_key') or '')
        with results_lock:
            if jk and jk in reported_keys:
                return
            if jk:
                reported_keys.add(jk)
            results.append(item)
        if on_result is not None:
            try:
                on_result(item)
            except Exception as exc:
                log_failure(logger, 'SSH_RESULT_CALLBACK_FAILED', exc)

    def _make_cancelled_item(job: dict, message: str = '已取消导出') -> dict:
        server = job.get('server') or {}
        svc_id = str(job.get('service_id') or '')
        job_key = job.get('job_key') or make_job_key(str(server.get('id') or ''), svc_id)
        return {
            'ok': False,
            'cancelled': True,
            'server_id': server.get('id'),
            'server_name': server.get('name'),
            'service_id': svc_id,
            'service_name': str(job.get('service_name') or ''),
            'log_path': str(job.get('log_path') or ''),
            'host': server.get('host'),
            'local_path': '',
            'line_count': 0,
            'bytes': 0,
            'exit_status': -1,
            'message': message,
            'stderr': '',
            'job_key': job_key,
        }

    def _make_error_item(job: dict, message: str) -> dict:
        server = job.get('server') or {}
        svc_id = str(job.get('service_id') or '')
        job_key = job.get('job_key') or make_job_key(str(server.get('id') or ''), svc_id)
        return {
            'ok': False,
            'server_id': server.get('id'),
            'server_name': server.get('name'),
            'service_id': svc_id,
            'service_name': str(job.get('service_name') or ''),
            'log_path': str(job.get('log_path') or ''),
            'host': server.get('host'),
            'local_path': '',
            'line_count': 0,
            'bytes': 0,
            'exit_status': -1,
            'message': message,
            'stderr': '',
            'job_key': job_key,
        }

    def _run_one(job: dict, *, shared_client=None) -> tuple[dict, bool]:
        """执行单条日志任务，返回 (结果字典, shared_client 是否损坏需要丢弃)。"""
        server = job.get('server') or {}
        svc_name = str(job.get('service_name') or '')
        svc_id = str(job.get('service_id') or '')
        path = str(job.get('log_path') or '')
        job_key = job.get('job_key') or make_job_key(str(server.get('id') or ''), svc_id)
        try:
            job_file_size = max(0, int(job.get('file_size') or 0))
        except (TypeError, ValueError):
            job_file_size = 0
        if cancel_event is not None and cancel_event.is_set():
            return _make_cancelled_item(job), False

        def _forward_progress(info: dict) -> None:
            if on_progress is None:
                return
            payload = dict(info)
            payload['job_key'] = job_key
            try:
                on_progress(payload)
            except Exception:
                pass

        try:
            result = extract_log_from_server(
                server,
                log_path=path,
                keyword=keyword,
                extra_keywords=extra_keywords,
                context_lines=context_lines,
                case_insensitive=case_insensitive,
                export_dir=export_dir,
                timeout_sec=timeout,
                service_name=svc_name,
                service_id=svc_id,
                cancel_event=cancel_event,
                file_size=job_file_size,
                on_progress=_forward_progress if on_progress is not None else None,
                on_handle=tracker.register,
                shared_client=shared_client,
                reserved_local_paths=used_local_paths,
                local_path_lock=local_path_lock,
            )
            result['job_key'] = job_key
            return result, False
        except OpsExportCancelled as exc:
            return _make_cancelled_item(job, str(exc) or '已取消导出'), True
        except OpsSshError as exc:
            log_failure(logger, 'SSH_LOG_EXTRACT_FAILED', exc, level=logging.WARNING, with_message=True)
            logger.warning(
                'SSH_LOG_EXTRACT_FAILED server_id=%s service_id=%s',
                server.get('id'), svc_id,
            )
            broken = shared_client is not None and (
                not _client_transport_active(shared_client) or '超时' in str(exc)
            )
            return _make_error_item(job, str(exc)), broken
        except Exception as exc:  # pragma: no cover
            log_failure(logger, 'SSH_LOG_EXTRACT_UNEXPECTED', exc)
            logger.error(
                'SSH_LOG_EXTRACT_UNEXPECTED server_id=%s service_id=%s',
                server.get('id'), svc_id,
            )
            return _make_error_item(job, str(exc) or exc.__class__.__name__), True

    def _run_host_group(group_jobs: list[dict]) -> None:
        """同机多服务复用 1 条 SSH 连接顺次执行，避免同机并发建连风暴与磁盘 IO 争抢。"""
        if not group_jobs:
            return
        if len(group_jobs) == 1:
            item, _ = _run_one(group_jobs[0], shared_client=None)
            _emit_result_once(item)
            return

        host_client = None
        first_server = group_jobs[0].get('server') or {}
        try:
            for idx, job in enumerate(group_jobs):
                if cancel_event is not None and cancel_event.is_set():
                    for rest in group_jobs[idx:]:
                        _emit_result_once(_make_cancelled_item(rest))
                    return
                if host_client is not None and not _client_transport_active(host_client):
                    tracker.unregister(host_client)
                    close_ssh_client(host_client)
                    host_client = None
                if host_client is None:
                    server = job.get('server') or first_server
                    if on_progress is not None:
                        try:
                            on_progress({
                                'phase': 'connecting',
                                'job_key': job.get('job_key') or make_job_key(
                                    str(server.get('id') or ''), str(job.get('service_id') or ''),
                                ),
                                'server_id': server.get('id'),
                                'server_name': server.get('name'),
                                'service_id': str(job.get('service_id') or ''),
                                'service_name': str(job.get('service_name') or ''),
                                'log_path': str(job.get('log_path') or ''),
                                'remote_size': int(job.get('file_size') or 0),
                                'bytes': 0,
                                'line_count': 0,
                                'elapsed_sec': 0.0,
                            })
                        except Exception:
                            pass
                    try:
                        host_client = open_ssh_client(
                            server,
                            timeout_sec=connect_timeout,
                            cancel_event=cancel_event,
                            on_handle=tracker.register,
                        )
                        _ensure_transport_keepalive(host_client, 15)
                    except OpsConnectionCancelled:
                        for rest in group_jobs[idx:]:
                            _emit_result_once(_make_cancelled_item(rest))
                        return
                    except OpsSshError as exc:
                        # 整机连不上（超时/认证失败/不可达）：同机剩余服务直接返回该连接失败，避免重复等 N 轮超时
                        msg = str(exc)
                        log_failure(logger, 'SSH_LOG_EXTRACT_FAILED', exc, level=logging.WARNING, with_message=True)
                        for rest in group_jobs[idx:]:
                            _emit_result_once(_make_error_item(rest, msg))
                        return
                    except Exception as exc:
                        msg = str(exc) or exc.__class__.__name__
                        for rest in group_jobs[idx:]:
                            _emit_result_once(_make_error_item(rest, msg))
                        return
                item, broken = _run_one(job, shared_client=host_client)
                _emit_result_once(item)
                if broken and host_client is not None:
                    tracker.unregister(host_client)
                    close_ssh_client(host_client)
                    host_client = None
        finally:
            if host_client is not None:
                tracker.unregister(host_client)
                close_ssh_client(host_client)

    # 按服务器身份分组：跨主机并发、同主机复用连接
    host_groups: list[list[dict]] = []
    group_index: dict[tuple, int] = {}
    for job in jobs:
        srv = job.get('server') or {}
        gk = (
            str(srv.get('id') or ''),
            str(srv.get('host') or ''),
            int(srv.get('port') or 22),
            str(srv.get('username') or ''),
        )
        if gk not in group_index:
            group_index[gk] = len(host_groups)
            host_groups.append([])
        host_groups[group_index[gk]].append(job)

    try:
        if len(host_groups) == 1 or workers == 1:
            for grp in host_groups:
                _run_host_group(grp)
        else:
            pool = ThreadPoolExecutor(max_workers=min(workers, len(host_groups)))
            futures = {pool.submit(_run_host_group, grp): grp for grp in host_groups}
            pending = set(futures.keys())
            cancel_grace_deadline: float | None = None
            try:
                while pending:
                    done_now = {f for f in pending if f.done()}
                    if not done_now:
                        if cancel_event is not None and cancel_event.is_set():
                            tracker.close_all()
                            if cancel_grace_deadline is None:
                                cancel_grace_deadline = time.monotonic() + 2.5
                            elif time.monotonic() >= cancel_grace_deadline:
                                # 极端防御（如系统 DNS 解析阻塞）：放行主流程，不再让界面死锁在「正在取消…」
                                break
                        time.sleep(0.05)
                        continue
                    for fut in done_now:
                        pending.discard(fut)
                        try:
                            fut.result()
                        except Exception as exc:
                            log_failure(logger, 'SSH_LOG_EXTRACT_UNEXPECTED', exc)
                            for job in futures[fut]:
                                _emit_result_once(
                                    _make_cancelled_item(job)
                                    if (cancel_event is not None and cancel_event.is_set())
                                    else _make_error_item(job, str(exc) or exc.__class__.__name__)
                                )
            finally:
                for fut in pending:
                    fut.cancel()
                    for job in futures[fut]:
                        _emit_result_once(_make_cancelled_item(job))
                pool.shutdown(wait=False, cancel_futures=True)
    finally:
        done_event.set()
        if cancel_event is not None and cancel_event.is_set():
            tracker.close_all()
        if watcher_thread is not None and watcher_thread.is_alive():
            watcher_thread.join(timeout=0.2)

    order = {str(j.get('job_key') or i): i for i, j in enumerate(jobs)}
    with results_lock:
        ordered = list(results)
    ordered.sort(key=lambda r: order.get(str(r.get('job_key')), 9999))
    return ordered

def _clean_password(password: str) -> str:
    """清理粘贴带来的换行；保留密码内部空格。"""
    text = str(password or '')
    # 去掉首尾空白与粘贴时的 \\r\\n，避免「肉眼看不见」的换行导致认证失败
    text = text.replace('\r', '').replace('\n', '')
    return text.strip()


def _resolve_password(server: dict, password_override: str | None = None) -> str:
    if password_override is not None and str(password_override) != '':
        password = _clean_password(password_override)
    else:
        password = _clean_password(decrypt_secret(server.get('password_token') or ''))
    if not password:
        raise OpsSshError('密码为空，请编辑服务器并重新输入/粘贴密码后保存')
    return password


def _key_passphrase_token(item: dict) -> str:
    if item.get('key_passphrase') is not None and str(item.get('key_passphrase')) != '':
        return encrypt_secret(str(item.get('key_passphrase')))
    return str(item.get('key_passphrase_token') or '')


def _allowed_auth_types(exc: BaseException) -> list[str]:
    allowed = getattr(exc, 'allowed_types', None)
    return [str(x) for x in allowed] if isinstance(allowed, (list, tuple)) else []


def _friendly_ssh_error(exc: BaseException) -> str:
    """把 paramiko 常见英文错误转成中文可读说明。"""
    raw = str(exc) or exc.__class__.__name__
    low = raw.lower()
    name = exc.__class__.__name__
    allowed = _allowed_auth_types(exc)
    if name == 'BadAuthenticationType' and 'password' not in allowed and 'keyboard-interactive' not in allowed:
        return (
            '该服务器不允许密码登录，只接受：' + ('、'.join(allowed) or '密钥') + '。\n'
            '请编辑服务器，把「登录方式」改为「密钥」，并选择私钥文件'
            '（不选则使用本机 ~/.ssh 下的默认密钥 / ssh-agent）。'
        )
    if name in ('PasswordRequiredException',) or 'private key file is encrypted' in low:
        return '私钥已加密：请在服务器配置里填写私钥口令。'
    if isinstance(exc, FileNotFoundError) or 'no such file' in low:
        return f'找不到私钥文件：{raw}'
    if name == 'SSHException' and 'no authentication methods available' in low:
        return '没有可用的私钥：请在服务器配置里选择私钥文件，或确认本机 ~/.ssh 下有已授权的密钥。'
    if 'authentication failed' in low or name in ('AuthenticationException', 'BadAuthenticationType'):
        return (
            '认证失败：用户名或密码不正确。\n'
            '请检查：\n'
            '1）用户名是否写全（区分大小写）\n'
            '2）密码是否粘贴时带了多余空格/换行（可点「显示」核对）\n'
            '3）该机是否允许密码登录（部分环境仅密钥）'
        )
    if 'timed out' in low or 'timeout' in low:
        return '连接超时：主机不可达，或 SSH 端口未开放 / 被防火墙拦截。'
    if 'connection refused' in low:
        return '连接被拒绝：请确认目标机 SSH 服务已启动，端口填写正确。'
    if 'no route' in low or 'network is unreachable' in low:
        return '网络不可达：请检查是否在同一网段、是否需要 VPN。'
    if 'name or service not known' in low or 'getaddrinfo' in low or 'nodename nor servname' in low:
        return '主机名无法解析：请改用 IP 地址，或检查 DNS。'
    # 其它错误：尽量中文包装，避免只丢一行英文
    if raw and any(ord(ch) > 127 for ch in raw):
        return raw
    return f'连接失败：{raw}'


def _register_handle(on_handle: Callable[[object], None] | None, handle) -> None:
    if on_handle is not None and handle is not None:
        try:
            on_handle(handle)
        except Exception:
            pass


def _open_cancelable_socket(
    host: str,
    port: int,
    deadline: float,
    cancel_event: threading.Event | None = None,
    on_handle: Callable[[object], None] | None = None,
) -> socket.socket:
    if cancel_event is not None and cancel_event.is_set():
        raise OpsConnectionCancelled('已取消连接测试')
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        raise socket.timeout('timed out')
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError('getaddrinfo returned empty')
    last_exc: BaseException | None = None
    total_addrs = len(infos)
    for idx, (family, socktype, proto, _canon, sockaddr) in enumerate(infos):
        if cancel_event is not None and cancel_event.is_set():
            raise OpsConnectionCancelled('已取消连接测试')
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            raise socket.timeout('timed out')
        left_addrs = max(1, total_addrs - idx)
        attempt_timeout = rem if left_addrs == 1 else min(rem, max(4.0, rem / left_addrs))
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(attempt_timeout)
            _register_handle(on_handle, sock)
            if cancel_event is not None and cancel_event.is_set():
                sock.close()
                raise OpsConnectionCancelled('已取消连接测试')
            sock.connect(sockaddr)
            if cancel_event is not None and cancel_event.is_set():
                sock.close()
                raise OpsConnectionCancelled('已取消连接测试')
            return sock
        except BaseException as exc:
            try:
                sock.close()
            except Exception:
                pass
            if isinstance(exc, OpsConnectionCancelled):
                raise
            if cancel_event is not None and cancel_event.is_set():
                raise OpsConnectionCancelled('已取消连接测试') from exc
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    raise OSError('connection failed')


def open_ssh_client(
    server: dict,
    password_override: str | None = None,
    timeout_sec: int = 30,
    *,
    cancel_event: threading.Event | None = None,
    on_handle: Callable[[object], None] | None = None,
):
    """打开并返回已连接的 paramiko.SSHClient（调用方负责 close）。"""
    if not paramiko_available():
        raise OpsSshError('未安装 paramiko')
    if cancel_event is not None and cancel_event.is_set():
        raise OpsConnectionCancelled('已取消连接测试')
    host = str(server.get('host') or '').strip()
    username = str(server.get('username') or '').strip()
    if not host or not username:
        raise OpsSshError('主机或用户名为空')
    timeout = max(5, min(300, int(timeout_sec or 30)))
    port = int(server.get('port') or 22)
    deadline = time.monotonic() + float(timeout)
    if server_auth_method(server) == AUTH_KEY and not password_override:
        try:
            return _connect_with_key(
                server,
                host,
                port,
                username,
                timeout,
                cancel_event=cancel_event,
                on_handle=on_handle,
                deadline=deadline,
            )
        except OpsSshError:
            raise
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise OpsConnectionCancelled('已取消连接测试') from exc
            raise OpsSshError(_friendly_ssh_error(exc)) from exc
    password = _resolve_password(server, password_override)
    client = _new_ssh_client(port)
    _register_handle(on_handle, client)
    use_cancelable = cancel_event is not None or on_handle is not None
    pre_sock = None
    try:
        connect_kwargs = {
            'hostname': host,
            'port': port,
            'username': username,
            'password': password,
            'timeout': timeout,
            'allow_agent': False,
            'look_for_keys': False,
            'banner_timeout': timeout,
            'auth_timeout': timeout,
        }
        if use_cancelable:
            pre_sock = _open_cancelable_socket(host, port, deadline, cancel_event, on_handle)
            rem = max(0.5, deadline - time.monotonic())
            connect_kwargs['sock'] = pre_sock
            connect_kwargs['timeout'] = rem
            connect_kwargs['banner_timeout'] = rem
            connect_kwargs['auth_timeout'] = rem
        client.connect(**connect_kwargs)
        if cancel_event is not None and cancel_event.is_set():
            close_ssh_client(client)
            raise OpsConnectionCancelled('已取消连接测试')
        return client
    except (HostKeyChangedError, OpsConnectionCancelled):
        close_ssh_client(client)
        if pre_sock is not None:
            try:
                pre_sock.close()
            except Exception:
                pass
        raise
    except Exception as first_exc:
        if cancel_event is not None and cancel_event.is_set():
            close_ssh_client(client)
            if pre_sock is not None:
                try:
                    pre_sock.close()
                except Exception:
                    pass
            raise OpsConnectionCancelled('已取消连接测试') from first_exc
        # BUG-016: 共享单次连接总截止时间；网络/握手超时类失败不再消耗第二轮完整 timeout。
        remaining = deadline - time.monotonic()
        is_timeout_or_net = isinstance(first_exc, (socket.timeout, TimeoutError, OSError)) or (
            'banner' in str(first_exc).lower() or 'timed out' in str(first_exc).lower()
        )
        if is_timeout_or_net or remaining < 0.5:
            close_ssh_client(client)
            if pre_sock is not None:
                try:
                    pre_sock.close()
                except Exception:
                    pass
            raise OpsSshError(_friendly_ssh_error(first_exc)) from first_exc
        retry_timeout = max(0.5, remaining)
        # 服务器禁用了密码登录、只收公钥：自动用本机 ~/.ssh 默认密钥 / ssh-agent 再试一次
        if 'publickey' in _allowed_auth_types(first_exc) and 'password' not in _allowed_auth_types(first_exc):
            close_ssh_client(client)
            try:
                return _connect_with_key(
                    server,
                    host,
                    port,
                    username,
                    retry_timeout,
                    cancel_event=cancel_event,
                    on_handle=on_handle,
                    deadline=deadline,
                )
            except OpsConnectionCancelled:
                raise
            except Exception:
                if cancel_event is not None and cancel_event.is_set():
                    raise OpsConnectionCancelled('已取消连接测试')
                raise OpsSshError(_friendly_ssh_error(first_exc)) from first_exc
        # 部分环境仅 keyboard-interactive 收密码：先建会话再 interactive
        close_ssh_client(client)
        sock = None
        transport = None
        client = _new_ssh_client(port)
        _register_handle(on_handle, client)
        try:
            if use_cancelable:
                sock = _open_cancelable_socket(host, port, deadline, cancel_event, on_handle)
            else:
                sock = socket.create_connection((host, port), timeout=retry_timeout)
            transport = paramiko.Transport(sock)
            _register_handle(on_handle, transport)
            rem_after_sock = max(0.5, deadline - time.monotonic())
            transport.banner_timeout = rem_after_sock
            transport.auth_timeout = rem_after_sock
            transport.start_client(timeout=rem_after_sock)
            if cancel_event is not None and cancel_event.is_set():
                raise OpsConnectionCancelled('已取消连接测试')
            # 直接用 Transport 不走 SSHClient 的指纹回调：这里手动校验
            _verify_or_remember_host_key(host, port, transport.get_remote_server_key())

            def _handler(title, instructions, prompt_list):  # noqa: ARG001
                # 每个 prompt 回填同一密码（常见「Password:」）
                return [password for _p in prompt_list]

            try:
                transport.auth_password(username, password)
            except Exception:
                if cancel_event is not None and cancel_event.is_set():
                    raise OpsConnectionCancelled('已取消连接测试')
                transport.auth_interactive(username, _handler)
            if not transport.is_authenticated():
                raise first_exc
            client._transport = transport  # noqa: SLF001 — 复用已认证 transport
            return client
        except (HostKeyChangedError, OpsConnectionCancelled):
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            close_ssh_client(client)
            raise
        except Exception:
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            close_ssh_client(client)
            if cancel_event is not None and cancel_event.is_set():
                raise OpsConnectionCancelled('已取消连接测试')
            raise OpsSshError(_friendly_ssh_error(first_exc)) from first_exc


def _connect_with_key(
    server: dict,
    host: str,
    port: int,
    username: str,
    timeout: float,
    *,
    cancel_event: threading.Event | None = None,
    on_handle: Callable[[object], None] | None = None,
    deadline: float | None = None,
):
    """私钥登录：指定 key_path 时只用该文件；否则用 ssh-agent 与本机 ~/.ssh 默认密钥。"""
    if cancel_event is not None and cancel_event.is_set():
        raise OpsConnectionCancelled('已取消连接测试')
    key_path = os.path.expandvars(os.path.expanduser(str(server.get('key_path') or '').strip()))
    if key_path and not os.path.isfile(key_path):
        raise OpsSshError(f'找不到私钥文件：{key_path}')
    # 测试连接时口令可能尚未加密落盘（明文只在内存里）
    passphrase = _clean_password(
        str(server.get('key_passphrase') or '') or decrypt_secret(server.get('key_passphrase_token') or '')
    ) or None
    client = _new_ssh_client(port)
    _register_handle(on_handle, client)
    use_cancelable = cancel_event is not None or on_handle is not None
    pre_sock = None
    eff_deadline = deadline if deadline is not None else (time.monotonic() + float(timeout))
    try:
        connect_kwargs = {
            'hostname': host,
            'port': port,
            'username': username,
            'key_filename': key_path or None,
            'passphrase': passphrase,
            'allow_agent': not key_path,
            'look_for_keys': not key_path,
            'timeout': timeout,
            'banner_timeout': timeout,
            'auth_timeout': timeout,
        }
        if use_cancelable:
            pre_sock = _open_cancelable_socket(host, port, eff_deadline, cancel_event, on_handle)
            rem = max(0.5, eff_deadline - time.monotonic())
            connect_kwargs['sock'] = pre_sock
            connect_kwargs['timeout'] = rem
            connect_kwargs['banner_timeout'] = rem
            connect_kwargs['auth_timeout'] = rem
        client.connect(**connect_kwargs)
        if cancel_event is not None and cancel_event.is_set():
            close_ssh_client(client)
            raise OpsConnectionCancelled('已取消连接测试')
        return client
    except Exception:
        close_ssh_client(client)
        if pre_sock is not None:
            try:
                pre_sock.close()
            except Exception:
                pass
        if cancel_event is not None and cancel_event.is_set():
            raise OpsConnectionCancelled('已取消连接测试')
        raise


# ── 主机指纹：首次连接记录，之后必须一致（防止被冒充的服务器截走密码/日志）──


class HostKeyChangedError(OpsSshError):
    pass


def _host_key_name(host: str, port: int) -> str:
    return host if int(port or 22) == 22 else f'[{host}]:{int(port)}'


def _key_fingerprint(key) -> str:
    import base64
    import hashlib
    digest = hashlib.sha256(key.asbytes()).digest()
    return 'SHA256:' + base64.b64encode(digest).decode('ascii').rstrip('=')


def _load_known_hosts_strict() -> dict:
    """严格读取主机指纹库：仅在文件不存在时视为空库；已有文件损坏或不可读时中止，避免覆盖历史记录。"""
    path = OPS_SSH_KNOWN_HOSTS_FILE
    if not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
    except (OSError, ValueError, TypeError) as exc:
        raise OpsSshError(
            f'主机指纹库读取失败或内容已损坏（{type(exc).__name__}），为避免误信任并覆盖历史记录已中止连接。'
            f'请检查文件：{os.path.basename(path)}'
        ) from exc
    if not isinstance(data, dict):
        raise OpsSshError(
            f'主机指纹库格式无效，为避免覆盖历史记录已中止连接。请检查文件：{os.path.basename(path)}'
        )
    return data


def load_known_hosts() -> dict:
    return _load_known_hosts_strict()


def forget_host_key(host: str, port: int = 22) -> bool:
    """用户确认服务器重装后，清除记录的指纹；下次连接重新信任。"""
    with _KNOWN_HOSTS_LOCK:
        data = _load_known_hosts_strict()
        removed = data.pop(_host_key_name(str(host or '').strip(), port), None) is not None
        if removed:
            _write_json(OPS_SSH_KNOWN_HOSTS_FILE, data)
        return removed


def _verify_or_remember_host_key(host: str, port: int, key) -> None:
    name = _host_key_name(host, port)
    fingerprint = _key_fingerprint(key)
    key_type = key.get_name()
    with _KNOWN_HOSTS_LOCK:
        data = _load_known_hosts_strict()
        saved = data.get(name)
        if isinstance(saved, dict) and saved.get('fingerprint'):
            if saved.get('fingerprint') != fingerprint or saved.get('key_type') != key_type:
                raise HostKeyChangedError(
                    f'服务器 {host}:{port} 的主机指纹和上次不一致，已拒绝连接。\n'
                    f'上次：{saved.get("key_type")} {saved.get("fingerprint")}\n'
                    f'这次：{key_type} {fingerprint}\n'
                    '如果确认是服务器重装或换了密钥，请在「更多操作 → 重置当前服务器指纹」后重连；'
                    '否则可能是被冒充的服务器，请先联系运维确认。'
                )
            return
        data[name] = {
            'key_type': key_type,
            'fingerprint': fingerprint,
            'first_seen': datetime.now().isoformat(timespec='seconds'),
        }
        _write_json(OPS_SSH_KNOWN_HOSTS_FILE, data)


if paramiko is not None:
    class _TrustOnFirstUsePolicy(paramiko.MissingHostKeyPolicy):
        """paramiko 回调：未知主机时校验/记录我们自己的指纹库。"""

        def __init__(self, port: int):
            self._port = int(port or 22)

        def missing_host_key(self, client, hostname, key):
            host = hostname[1:].split(']:')[0] if hostname.startswith('[') else hostname
            _verify_or_remember_host_key(host, self._port, key)
else:  # pragma: no cover - 无 paramiko 时不会建连接
    _TrustOnFirstUsePolicy = None


def _new_ssh_client(port: int):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(_TrustOnFirstUsePolicy(port))
    return client


def close_ssh_client(client) -> None:
    if client is None:
        return
    transport = None
    try:
        if hasattr(client, 'get_transport'):
            transport = client.get_transport()
    except Exception:
        transport = None
    try:
        client.close()
    except Exception:
        pass
    if transport is not None:
        try:
            transport.close()
        except Exception:
            pass


def _format_size(n: int) -> str:
    value = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return f'{int(value)} {unit}' if unit == 'B' else f'{value:.1f} {unit}'
        value /= 1024
    return f'{int(n)} B'


def list_remote_dir(client, path: str = '.', *, timeout_sec: float = 20.0) -> list[dict]:
    """SFTP 列出目录。返回 [{name,path,is_dir,size,size_text,mtime,mtime_text}]。"""
    if client is None:
        raise OpsSshError('未连接服务器')
    remote = str(path or '.').strip() or '.'
    try:
        sftp = _open_sftp_with_timeout(client, timeout_sec=timeout_sec)
    except Exception as exc:
        raise OpsSshError(f'无法打开 SFTP：{exc}') from exc
    try:
        try:
            # 规范化路径
            if remote not in ('.', '/'):
                remote = sftp.normalize(remote)
            else:
                remote = sftp.normalize(remote)
        except Exception as exc:
            logger.debug('SSH_SFTP_NORMALIZE_FAILED: %s', type(exc).__name__)
        try:
            attrs = sftp.listdir_attr(remote)
        except FileNotFoundError as exc:
            raise OpsSshError(f'目录不存在：{remote}') from exc
        except PermissionError as exc:
            raise OpsSshError(f'无权限访问：{remote}') from exc
        except Exception as exc:
            raise OpsSshError(str(exc) or '列目录失败') from exc

        entries = []
        for attr in attrs:
            name = attr.filename
            if name in ('.', '..'):
                continue
            mode = int(getattr(attr, 'st_mode', 0) or 0)
            is_dir = stat_mod.S_ISDIR(mode)
            size = int(getattr(attr, 'st_size', 0) or 0)
            mtime = int(getattr(attr, 'st_mtime', 0) or 0)
            full = remote.rstrip('/') + '/' + name if remote != '/' else '/' + name
            if remote == '.':
                full = name
            try:
                mtime_text = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M') if mtime else ''
            except (OverflowError, OSError, ValueError):
                mtime_text = ''
            entries.append({
                'name': name,
                'path': full,
                'is_dir': bool(is_dir),
                'size': size,
                'size_text': '--' if is_dir else _format_size(size),
                'mtime': mtime,
                'mtime_text': mtime_text,
                'mode': mode,
            })
        entries.sort(key=lambda e: (0 if e['is_dir'] else 1, e['name'].casefold()))
        return entries
    finally:
        try:
            sftp.close()
        except Exception:
            pass


def _looks_like_log_file(name: str) -> bool:
    n = str(name or '').casefold()
    if not n:
        return False
    # 保留唯一约定文件名 .log；其他隐藏文件仍不作为日志候选。
    if n.startswith('.') and n != '.log':
        return False
    # 常见：.log / app.log / app-2026-07-23.log / app.log.1 / app.log.gz
    if n.endswith(('.log', '.log.gz', '.out', '.txt')):
        return True
    if '.log.' in n:  # app.log.20260723 / app.log.1
        return True
    return False


def list_remote_log_files(
    client,
    path: str,
    *,
    timeout_sec: float = 20.0,
    on_handle: Callable[[object], None] | None = None,
) -> list[dict]:
    """列出日志文件候选。

    - path 指向文件：返回该文件一条
    - path 指向目录：返回目录下（非递归）匹配的 .log 等，按修改时间新→旧
    每项：name, path, size, size_text, mtime, mtime_text, is_dir=False
    """
    if client is None:
        raise OpsSshError('未连接服务器')
    remote = str(path or '').strip()
    if not remote:
        raise OpsSshError('日志路径为空')
    try:
        sftp = _open_sftp_with_timeout(client, timeout_sec=timeout_sec, on_handle=on_handle)
    except Exception as exc:
        raise OpsSshError(f'无法打开 SFTP：{exc}') from exc
    try:
        try:
            remote = sftp.normalize(remote)
        except Exception as exc:
            logger.debug('SSH_SFTP_NORMALIZE_FAILED: %s', type(exc).__name__)
        try:
            st = sftp.stat(remote)
        except FileNotFoundError as exc:
            raise OpsSshError(f'路径不存在：{remote}') from exc
        except Exception as exc:
            raise OpsSshError(f'无法访问路径：{exc}') from exc

        mode = int(getattr(st, 'st_mode', 0) or 0)
        if not stat_mod.S_ISDIR(mode):
            # 单文件
            name = remote.rsplit('/', 1)[-1] if '/' in remote else remote
            mtime = int(getattr(st, 'st_mtime', 0) or 0)
            size = int(getattr(st, 'st_size', 0) or 0)
            try:
                mtime_text = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M') if mtime else ''
            except (OverflowError, OSError, ValueError):
                mtime_text = ''
            return [{
                'name': name,
                'path': remote,
                'is_dir': False,
                'size': size,
                'size_text': _format_size(size),
                'mtime': mtime,
                'mtime_text': mtime_text,
            }]

        # 目录：列出日志文件
        try:
            attrs = sftp.listdir_attr(remote)
        except Exception as exc:
            raise OpsSshError(f'无法列出日志目录：{exc}') from exc
        files = []
        for attr in attrs:
            name = attr.filename
            if name in ('.', '..'):
                continue
            amode = int(getattr(attr, 'st_mode', 0) or 0)
            if stat_mod.S_ISDIR(amode):
                continue
            if not _looks_like_log_file(name):
                continue
            full = remote.rstrip('/') + '/' + name if remote != '/' else '/' + name
            mtime = int(getattr(attr, 'st_mtime', 0) or 0)
            size = int(getattr(attr, 'st_size', 0) or 0)
            try:
                mtime_text = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M') if mtime else ''
            except (OverflowError, OSError, ValueError):
                mtime_text = ''
            files.append({
                'name': name,
                'path': full,
                'is_dir': False,
                'size': size,
                'size_text': _format_size(size),
                'mtime': mtime,
                'mtime_text': mtime_text,
            })
        files.sort(key=lambda e: (-int(e.get('mtime') or 0), str(e.get('name') or '').casefold()))
        return files
    finally:
        try:
            sftp.close()
        except Exception:
            pass


def remote_home_dir(client, *, timeout_sec: float = 15.0) -> str:
    if client is None:
        raise OpsSshError('未连接服务器')
    try:
        sftp = _open_sftp_with_timeout(client, timeout_sec=timeout_sec)
        try:
            return sftp.normalize('.')
        finally:
            sftp.close()
    except Exception:
        # 回退
        try:
            _stdin, stdout, _stderr = client.exec_command('pwd', timeout=10)
            text = stdout.read().decode('utf-8', errors='replace').strip()
            return text or '/'
        except Exception as exc:
            raise OpsSshError(f'无法获取家目录：{exc}') from exc


def safe_download_filename(name: str) -> str:
    """本地保存用的文件名：去掉路径和 Windows 非法字符，不带回远端内容。"""
    base = str(name or '').replace('\\', '/').split('/')[-1].strip()
    cleaned = []
    for ch in base:
        if ch in '<>:"|?*' or ord(ch) < 32:
            cleaned.append('_')
        else:
            cleaned.append(ch)
    base = ''.join(cleaned).rstrip(' .')
    if not base or base in ('.', '..'):
        return 'download'
    return base[:180]


def download_remote_file(
    client,
    remote_path: str,
    local_path: str,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout_sec: float = 30.0,
    on_handle: Callable[[object], None] | None = None,
) -> dict:
    """SFTP 流式分块下载单个文件到本地路径，支持实时进度、可取消与通道超时保护。"""
    if client is None:
        raise OpsSshError('未连接服务器')
    if cancel_event is not None and cancel_event.is_set():
        raise OpsDownloadCancelled('已取消下载')
    remote = str(remote_path or '').strip()
    local = str(local_path or '').strip()
    if not remote or remote in ('.', '..') or remote.endswith('/'):
        raise OpsSshError('请选择文件，不能下载目录')
    if '\x00' in remote or '\x00' in local:
        raise OpsSshError('路径含非法字符')
    if not local or local.endswith(('\\', '/')) or os.path.isdir(local):
        raise OpsSshError('请指定本机保存的文件名')
    _ensure_transport_keepalive(client, 15)
    io_timeout = max(10.0, min(120.0, float(timeout_sec or 30.0)))
    try:
        sftp = _open_sftp_with_timeout(client, timeout_sec=io_timeout, on_handle=on_handle)
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise OpsDownloadCancelled('已取消下载') from exc
        raise OpsSshError(f'无法打开 SFTP：{exc}') from exc
    tmp_path = ''
    remote_file = None
    try:
        try:
            remote = sftp.normalize(remote)
        except Exception as exc:
            logger.debug('SSH_SFTP_NORMALIZE_FAILED: %s', type(exc).__name__)
        try:
            st = sftp.stat(remote)
        except FileNotFoundError as exc:
            raise OpsSshError(f'文件不存在：{remote}') from exc
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise OpsDownloadCancelled('已取消下载') from exc
            raise OpsSshError(f'无法访问文件：{exc}') from exc
        mode = int(getattr(st, 'st_mode', 0) or 0)
        if stat_mod.S_ISDIR(mode):
            raise OpsSshError('这是文件夹，请进入后选择文件再下载')
        if cancel_event is not None and cancel_event.is_set():
            raise OpsDownloadCancelled('已取消下载')
        parent = os.path.dirname(os.path.abspath(local))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        source_size = getattr(st, 'st_size', None)
        expected_total = max(0, int(source_size or 0))
        tmp_path = f'{local}.ptdl-{uuid.uuid4().hex[:8]}.part'
        transferred = 0
        last_cb_at = 0.0
        chunk_size = 256 * 1024  # 256KB 分块兼顾吞吐与取消响应

        def _report(force: bool = False) -> None:
            nonlocal last_cb_at
            if on_progress is None:
                return
            now_t = time.monotonic()
            if not force and (now_t - last_cb_at) < 0.15:
                return
            last_cb_at = now_t
            try:
                on_progress(int(transferred), int(expected_total))
            except Exception:
                pass

        _report(force=True)
        try:
            remote_file = sftp.file(remote, 'rb')
            _register_handle(on_handle, remote_file)
            if expected_total > 0 and hasattr(remote_file, 'prefetch'):
                try:
                    remote_file.prefetch(expected_total)
                except Exception:
                    pass
            with open(tmp_path, 'wb') as out_stream:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise OpsDownloadCancelled('已取消下载')
                    chunk = remote_file.read(chunk_size)
                    if not chunk:
                        break
                    out_stream.write(chunk)
                    transferred += len(chunk)
                    _report(force=False)
            if cancel_event is not None and cancel_event.is_set():
                raise OpsDownloadCancelled('已取消下载')
            if source_size is not None and transferred < expected_total:
                raise OpsSshError(
                    f'远端文件提前结束，预计 {expected_total} 字节，实际收到 {transferred} 字节。'
                    '本地文件未替换，请检查远端文件是否已变化。'
                )
            _report(force=True)
            last_replace_err: OSError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp_path, local)
                    last_replace_err = None
                    break
                except PermissionError as exc:
                    last_replace_err = exc
                    time.sleep(0.05 * (attempt + 1))
            if last_replace_err is not None:
                raise last_replace_err
            tmp_path = ''
        except OpsSshError:
            raise
        except socket.timeout as exc:
            raise OpsSshError(f'下载超时（{int(io_timeout)}s 未收到数据，请检查网络后重试）') from exc
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise OpsDownloadCancelled('已取消下载') from exc
            raise OpsSshError(f'下载失败：{exc}') from exc
        try:
            size = os.path.getsize(local)
        except OSError:
            size = transferred or expected_total
        return {'remote': remote, 'local': local, 'size': size}
    finally:
        if remote_file is not None:
            try:
                remote_file.close()
            except Exception:
                pass
        try:
            sftp.close()
        except Exception:
            pass
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def parent_remote_path(path: str) -> str:
    p = str(path or '/').rstrip('/')
    if not p or p == '/':
        return '/'
    parent = os.path.dirname(p.replace('\\', '/'))
    return parent or '/'


def exec_remote(
    client,
    command: str,
    *,
    timeout_sec: int = 60,
    max_bytes: int = 2 * 1024 * 1024,
    cancel_event: threading.Event | None = None,
) -> dict:
    """执行远端命令，返回 stdout/stderr/exit_status（截断过大输出）。"""
    if client is None:
        raise OpsSshError('未连接服务器')
    if cancel_event is not None and cancel_event.is_set():
        raise OpsConnectionCancelled('已取消连接测试')
    cmd = str(command or '').strip()
    if not cmd:
        raise OpsSshError('命令为空')
    if any(ch in cmd for ch in ('\x00',)):
        raise OpsSshError('命令含非法字符')
    timeout = max(5, min(600, int(timeout_sec or 60)))
    deadline = time.monotonic() + float(timeout)
    channel = None
    try:
        _stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        channel = stdout.channel
        poll_slice = 0.5 if cancel_event is not None else float(timeout)
        channel.settimeout(min(poll_slice, float(timeout)))
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        total = 0
        while not channel.closed or channel.recv_ready() or channel.recv_stderr_ready():
            if cancel_event is not None and cancel_event.is_set():
                try:
                    channel.close()
                except Exception:
                    pass
                raise OpsConnectionCancelled('已取消连接测试')
            if channel.recv_ready():
                piece = channel.recv(65536)
                if piece:
                    total += len(piece)
                    if total <= max_bytes:
                        out_chunks.append(piece)
                    continue
            if channel.recv_stderr_ready():
                piece = channel.recv_stderr(65536)
                if piece:
                    err_chunks.append(piece)
                    continue
            if channel.exit_status_ready():
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise OpsSshError(f'命令超时（{timeout}s）')
            try:
                channel.settimeout(min(poll_slice, max(0.1, rem)))
                piece = channel.recv(65536)
                if not piece:
                    if channel.exit_status_ready():
                        break
                    continue
                total += len(piece)
                if total <= max_bytes:
                    out_chunks.append(piece)
            except socket.timeout:
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        channel.close()
                    except Exception:
                        pass
                    raise OpsConnectionCancelled('已取消连接测试')
                if channel.exit_status_ready():
                    break
                if time.monotonic() >= deadline:
                    raise OpsSshError(f'命令超时（{timeout}s）')
        exit_status = channel.recv_exit_status()
        try:
            err_rest = stderr.read()
            if err_rest:
                err_chunks.append(err_rest)
        except Exception as exc:
            logger.debug('SSH_STDERR_READ_FAILED: %s', type(exc).__name__)
        stdout_text = b''.join(out_chunks).decode('utf-8', errors='replace')
        stderr_text = b''.join(err_chunks).decode('utf-8', errors='replace')
        if total > max_bytes:
            stdout_text += f'\n...[输出已截断，超过 {max_bytes // 1024} KB]...\n'
        return {
            'command': cmd,
            'stdout': stdout_text,
            'stderr': stderr_text,
            'exit_status': exit_status,
            'bytes': total,
        }
    except OpsSshError:
        raise
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise OpsConnectionCancelled('已取消连接测试') from exc
        raise OpsSshError(str(exc) or exc.__class__.__name__) from exc
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass


def test_connection(
    server: dict,
    password_override: str | None = None,
    timeout_sec: int = 15,
    *,
    cancel_event: threading.Event | None = None,
    on_handle: Callable[[object], None] | None = None,
) -> dict:
    """探测 SSH 连通性。

    成功返回详情 dict：
      ok, host, port, username, name, elapsed_ms, remote_echo, uname
    失败抛 OpsSshError（消息可读）；取消抛 OpsConnectionCancelled。
    """
    if cancel_event is not None and cancel_event.is_set():
        raise OpsConnectionCancelled('已取消连接测试')
    host = str((server or {}).get('host') or '').strip()
    if not host:
        raise OpsSshError('主机地址为空')
    username = str((server or {}).get('username') or '').strip()
    if not username:
        raise OpsSshError('用户名为空')
    try:
        port = int((server or {}).get('port') or 22)
    except (TypeError, ValueError):
        port = 22
    name = str((server or {}).get('name') or host).strip() or host
    # 密码登录且无密码时尽早失败（密钥登录无需密码）
    is_key_auth = server_auth_method(server) == AUTH_KEY
    token = str((server or {}).get('password_token') or '')
    if not is_key_auth and password_override is None and not token and not (server or {}).get('password'):
        raise OpsSshError('未配置密码，请先编辑服务器并保存密码')

    total_timeout = max(5, min(60, int(timeout_sec or 15)))
    deadline = time.monotonic() + float(total_timeout)
    started = time.perf_counter()
    client = None
    try:
        open_kwargs = {'password_override': password_override, 'timeout_sec': total_timeout}
        if cancel_event is not None or on_handle is not None:
            open_kwargs['cancel_event'] = cancel_event
            open_kwargs['on_handle'] = on_handle
        client = open_ssh_client(server, **open_kwargs)
        _register_handle(on_handle, client)
        if cancel_event is not None and cancel_event.is_set():
            raise OpsConnectionCancelled('已取消连接测试')
        rem = max(5, int(deadline - time.monotonic()) + 1)
        exec_kwargs = {'timeout_sec': min(total_timeout, rem)}
        if cancel_event is not None:
            exec_kwargs['cancel_event'] = cancel_event
        # 基础回显 + 轻量环境信息（只读）
        result = exec_remote(
            client,
            'echo pengtools_ok; uname -n 2>/dev/null; uname -srm 2>/dev/null | head -n 1',
            **exec_kwargs,
        )
        stdout = (result.get('stdout') or '').strip()
        if 'pengtools_ok' not in stdout:
            raise OpsSshError('已建立 TCP/SSH 会话，但远端命令回显异常')
        lines = [ln.strip() for ln in stdout.splitlines() if ln.strip() and ln.strip() != 'pengtools_ok']
        hostname = lines[0] if lines else ''
        uname = lines[1] if len(lines) > 1 else (lines[0] if lines else '')
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return {
            'ok': True,
            'host': host,
            'port': port,
            'username': username,
            'name': name,
            'elapsed_ms': elapsed_ms,
            'remote_echo': 'pengtools_ok',
            'hostname': hostname,
            'uname': uname,
        }
    except OpsSshError:
        raise
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise OpsConnectionCancelled('已取消连接测试') from exc
        raise OpsSshError(str(exc) or exc.__class__.__name__) from exc
    finally:
        close_ssh_client(client)


def format_connection_ok(result: dict, language: str = 'zh') -> str:
    """把 test_connection 成功结果格式化为用户可读文案。"""
    r = result or {}
    if language != 'zh':
        parts = [
            f"SSH OK · {r.get('name') or r.get('host')}",
            f"{r.get('username')}@{r.get('host')}:{r.get('port')}",
            f"{r.get('elapsed_ms', 0)} ms",
        ]
        if r.get('hostname'):
            parts.append(f"hostname={r.get('hostname')}")
        if r.get('uname'):
            parts.append(str(r.get('uname')))
        return '\n'.join(parts)
    parts = [
        f"连通成功 · {r.get('name') or r.get('host')}",
        f"地址：{r.get('username')}@{r.get('host')}:{r.get('port')}",
        f"耗时：{r.get('elapsed_ms', 0)} ms",
    ]
    if r.get('hostname'):
        parts.append(f"主机名：{r.get('hostname')}")
    if r.get('uname'):
        parts.append(f"系统：{r.get('uname')}")
    return '\n'.join(parts)
