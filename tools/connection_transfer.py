# -*- coding: utf-8 -*-
"""连接配置导入导出引擎（模型服务 / 数据中心数据库 / 日志排查 SSH 服务器）。

支持两种导出模式：
1. ``sanitized``（默认脱敏模式）：
   - 彻底移除所有密码、API Token、私钥口令、传输层密钥密码以及 URI 内嵌密码；
   - 文件为明文 JSON，适合安全发给同事或做配置模板。
2. ``encrypted``（口令加密迁移包）：
   - 使用 PBKDF2-HMAC-SHA256 (600,000 次迭代) + AES-256-GCM 认证加密；
   - 将本机 DPAPI / Fernet 凭据在内存中解密并随包加密，跨机器导入后立即以目标机
     ``tools.secure_store`` 重新加密落盘；
   - 口令错误或文件被篡改会直接认证失败。

本模块严格属于 ``tools/`` 层，不导入 ``ui`` 或 ``panels``。
"""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
import re
import tempfile
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit
import uuid


BUNDLE_SCHEMA = 'pengtools.connections.bundle'
BUNDLE_FORMAT_VERSION = 1
BUNDLE_FILE_EXT = '.ptconn.json'

CATEGORY_MODELS = 'models'
CATEGORY_DATABASES = 'databases'
CATEGORY_SSH_SERVERS = 'ssh_servers'
ALL_CATEGORIES = (CATEGORY_MODELS, CATEGORY_DATABASES, CATEGORY_SSH_SERVERS)

MODE_SANITIZED = 'sanitized'
MODE_ENCRYPTED = 'encrypted'
VALID_MODES = (MODE_SANITIZED, MODE_ENCRYPTED)

CONFLICT_SKIP = 'skip'
CONFLICT_OVERWRITE = 'overwrite'
CONFLICT_RENAME = 'rename'
VALID_CONFLICT_POLICIES = (CONFLICT_SKIP, CONFLICT_OVERWRITE, CONFLICT_RENAME)

MAX_BUNDLE_BYTES = 16 * 1024 * 1024
MIN_PASSPHRASE_LENGTH = 6
_PBKDF2_ITERATIONS = 600_000
_PBKDF2_MIN_ITERATIONS = 100_000
_PBKDF2_MAX_ITERATIONS = 2_000_000
_SALT_BYTES = 16
_NONCE_BYTES = 12
_KEY_BYTES = 32

# 数据库连接已知凭据字段（在 connections.json 中为本机加密串）
_DB_ENCRYPTED_FIELDS = (
    'password',
    'ssh_password_token',
    'ssh_key_passphrase_token',
    'tls_client_key_password_token',
)
_DB_SECRET_EXACT_KEYS = frozenset({
    *_DB_ENCRYPTED_FIELDS,
    'ssh_password',
    'ssl_key_password',
    'wallet_password',
    'ssl_pwd',
    'key_passphrase',
    'passphrase',
    'secret',
    'api_key',
    'token',
})
_DB_NON_SECRET_KEYS = frozenset({
    'auth_method',
    'auth_mode',
    'ssh_auth_method',
    'ssh_private_key_path',
    'tls_client_key_path',
    'tls_client_cert_path',
    'tls_ca_path',
    'key_path',
})
_SECRET_KEY_PATTERN = re.compile(
    r'(?:^|_)(?:password|passwd|pwd|passphrase|secret|token|credential|api_key|private_key)(?:$|_)',
    re.I,
)
_URI_CRED_PATTERN = re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s:]+):([^/@\s]*)@')
_URI_ONLY_PASS_PATTERN = re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://):([^/@\s]*)@')
_LOCAL_CIPHER_PREFIXES = ('dpapi:', 'enc:', 'b64:')


class ConnectionTransferError(Exception):
    """稳定、面向用户的连接导入导出异常（不含任何明文凭据）。"""

    def __init__(self, message: str, *, code: str = 'TRANSFER_ERROR'):
        super().__init__(str(message or code))
        self.code = str(code or 'TRANSFER_ERROR')


@dataclass(frozen=True)
class StoreAdapters:
    """可注入的存储读写适配器，便于测试隔离，不接触真实用户 data 目录。"""

    load_models: Callable[[], dict[str, Any]] | None = None
    save_models: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    load_databases: Callable[[], list[dict[str, Any]]] | None = None
    save_databases: Callable[[list[dict[str, Any]]], Any] | None = None
    load_ssh_store: Callable[[], dict[str, Any]] | None = None
    save_ssh_store: Callable[[list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]] | None = None
    encrypt_local: Callable[[str], str] | None = None
    decrypt_local: Callable[[str], str] | None = None


@dataclass(frozen=True)
class PreviewItem:
    """预览列表中的单条连接记录。"""

    category: str
    item_id: str
    name: str
    subtitle: str
    has_credentials: bool
    conflict: bool
    conflict_reason: str = ''
    existing_id: str = ''
    existing_name: str = ''


@dataclass
class BundleInspection:
    """读取并检查导入文件后的元信息（加密包在解锁前 ``locked=True``）。"""

    source_path: str
    mode: str
    locked: bool
    format_version: int = BUNDLE_FORMAT_VERSION
    exported_at: str = ''
    source_kind: str = 'bundle'  # 'bundle' | 'claude_code'
    categories: tuple[str, ...] = ()
    counts: dict[str, int] = field(default_factory=dict)
    raw_envelope: dict[str, Any] = field(default_factory=dict, repr=False)
    payload: dict[str, Any] | None = field(default=None, repr=False)
    items: list[PreviewItem] = field(default_factory=list)


@dataclass
class CategoryImportStats:
    added: int = 0
    updated: int = 0
    renamed: int = 0
    skipped: int = 0
    failed: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def changed(self) -> int:
        return self.added + self.updated + self.renamed


@dataclass
class ImportResult:
    mode: str
    stats: dict[str, CategoryImportStats] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    failed_categories: list[str] = field(default_factory=list)

    @property
    def changed_categories(self) -> set[str]:
        return {cat for cat, st in self.stats.items() if st.changed > 0}

    @property
    def total_imported(self) -> int:
        return sum(st.changed for st in self.stats.values())

    @property
    def total_skipped(self) -> int:
        return sum(st.skipped for st in self.stats.values())

    @property
    def total_failed(self) -> int:
        return sum(st.failed for st in self.stats.values())


# ── 默认存储适配器 ──────────────────────────────────────────────────────────


def _default_load_models() -> dict[str, Any]:
    from tools.intranet_llm import load_model_catalog
    return load_model_catalog()


def _default_save_models(catalog: dict[str, Any]) -> dict[str, Any]:
    from tools.intranet_llm import save_model_catalog
    return save_model_catalog(catalog)


def _default_load_databases() -> list[dict[str, Any]]:
    from tools.db_connect import load_connections
    return load_connections()


def _default_save_databases(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from tools.db_connect import save_connections
    return save_connections(items)


def _default_load_ssh_store() -> dict[str, Any]:
    from tools.ops_ssh import load_server_store
    return load_server_store()


def _default_save_ssh_store(servers: list[dict[str, Any]], categories: list[dict[str, Any]]) -> dict[str, Any]:
    from tools.ops_ssh import save_server_store
    return save_server_store(servers=servers, categories=categories)


def _default_encrypt_local(plain: str) -> str:
    text = str(plain or '')
    if not text:
        return ''
    from tools.secure_store import encrypt_secret
    return encrypt_secret(text)


def _default_decrypt_local(stored: str) -> str:
    text = str(stored or '')
    if not text:
        return ''
    from tools.secure_store import decrypt_secret
    return decrypt_secret(text)


def _resolve_adapters(adapters: StoreAdapters | None) -> StoreAdapters:
    a = adapters or StoreAdapters()
    return StoreAdapters(
        load_models=a.load_models or _default_load_models,
        save_models=a.save_models or _default_save_models,
        load_databases=a.load_databases or _default_load_databases,
        save_databases=a.save_databases or _default_save_databases,
        load_ssh_store=a.load_ssh_store or _default_load_ssh_store,
        save_ssh_store=a.save_ssh_store or _default_save_ssh_store,
        encrypt_local=a.encrypt_local or _default_encrypt_local,
        decrypt_local=a.decrypt_local or _default_decrypt_local,
    )


# ── 工具函数：JSON 安全解析、脱敏、口令加解密 ────────────────────────────────


def _reject_json_constant(_value: str) -> None:
    raise ValueError('non-standard JSON constant')


def _atomic_write_json(path: str, payload: Mapping[str, Any]) -> None:
    target = os.path.abspath(str(path or '').strip())
    if not target:
        raise ConnectionTransferError('请指定导出文件路径', code='INVALID_PATH')
    directory = os.path.dirname(target) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.ptconn-', suffix='.tmp', dir=directory, text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target)
    except OSError as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise ConnectionTransferError(f'无法写入导出文件：{exc}', code='WRITE_FAILED') from exc
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_json_file_strict(path: str) -> Any:
    target = str(path or '').strip()
    if not target or not os.path.isfile(target):
        raise ConnectionTransferError('找不到指定的导入文件', code='FILE_NOT_FOUND')
    try:
        size = os.path.getsize(target)
    except OSError as exc:
        raise ConnectionTransferError(f'无法读取文件：{exc}', code='READ_FAILED') from exc
    if size > MAX_BUNDLE_BYTES:
        raise ConnectionTransferError('导入文件过大（超过 16 MB 上限）', code='FILE_TOO_LARGE')
    try:
        with open(target, 'rb') as stream:
            raw = stream.read(MAX_BUNDLE_BYTES + 1)
    except OSError as exc:
        raise ConnectionTransferError(f'无法读取文件：{exc}', code='READ_FAILED') from exc
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ConnectionTransferError('导入文件过大（超过 16 MB 上限）', code='FILE_TOO_LARGE')
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ConnectionTransferError('导入文件不是有效的 UTF-8 JSON 文件', code='INVALID_ENCODING') from exc
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except ValueError:
        # 兼容带注释的 Claude Code settings.json（JSONC）
        try:
            from tools.claude_code_import import strip_jsonc
            return json.loads(strip_jsonc(text), parse_constant=_reject_json_constant)
        except Exception as exc:
            raise ConnectionTransferError('导入文件不是有效的 JSON 格式', code='INVALID_JSON') from exc


def _is_db_secret_key(key: str) -> bool:
    lower = str(key or '').strip().lower()
    if not lower or lower in _DB_NON_SECRET_KEYS or lower.endswith('_path'):
        return False
    if lower in _DB_SECRET_EXACT_KEYS:
        return True
    return bool(_SECRET_KEY_PATTERN.search(lower))


def _strip_uri_credentials(value: str) -> str:
    """移除 URI 中内嵌密码，例如 mongodb://user:pass@host -> mongodb://user@host。"""
    text = str(value or '')
    if '://' not in text or '@' not in text:
        return text
    # 先处理标准 URL（保留用户名，仅去密码）
    try:
        parts = urlsplit(text)
        if parts.password is not None:
            host_part = parts.hostname or ''
            if ':' in host_part and not host_part.startswith('['):
                host_part = f'[{host_part}]'
            if parts.port is not None:
                host_part = f'{host_part}:{parts.port}'
            if parts.username:
                netloc = f'{parts.username}@{host_part}'
            else:
                netloc = host_part
            rebuilt = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
            if '@' in rebuilt and parts.password not in rebuilt:
                return rebuilt
            if not parts.username:
                return rebuilt
    except ValueError:
        pass
    cleaned = _URI_CRED_PATTERN.sub(r'\1\2@', text)
    cleaned = _URI_ONLY_PASS_PATTERN.sub(r'\1', cleaned)
    return cleaned


def _uri_has_password(value: str) -> bool:
    text = str(value or '')
    if '://' not in text or '@' not in text:
        return False
    try:
        parts = urlsplit(text)
        if parts.password:
            return True
    except ValueError:
        pass
    return bool(_URI_CRED_PATTERN.search(text) or _URI_ONLY_PASS_PATTERN.search(text))


def _scrub_db_mapping(obj: Any, *, depth: int = 0) -> Any:
    if depth > 20:
        return obj
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_db_secret_key(ks):
                if ks == 'password':
                    cleaned[ks] = ''
                continue
            cleaned[ks] = _scrub_db_mapping(v, depth=depth + 1)
        return cleaned
    if isinstance(obj, list):
        return [_scrub_db_mapping(item, depth=depth + 1) for item in obj]
    if isinstance(obj, str):
        return _strip_uri_credentials(obj)
    return obj


def _strip_local_cipher_blob(value: Any) -> str:
    text = str(value or '')
    if any(text.startswith(prefix) for prefix in _LOCAL_CIPHER_PREFIXES):
        return ''
    return text


def _derive_aead_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode('utf-8'))


def _bundle_aad(schema: str, version: int, mode: str) -> bytes:
    return f'{schema}|v{version}|{mode}'.encode('utf-8')


def _encrypt_payload(payload: Mapping[str, Any], passphrase: str) -> tuple[dict[str, Any], str]:
    pwd = str(passphrase or '')
    if len(pwd) < MIN_PASSPHRASE_LENGTH:
        raise ConnectionTransferError(
            f'导出口令至少需要 {MIN_PASSPHRASE_LENGTH} 个字符',
            code='PASSPHRASE_TOO_SHORT',
        )
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise ConnectionTransferError('当前环境缺少加密组件（cryptography），无法使用口令加密导出', code='CRYPTO_UNAVAILABLE') from exc

    plaintext = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    salt = os.urandom(_SALT_BYTES)
    nonce = os.urandom(_NONCE_BYTES)
    key = _derive_aead_key(pwd, salt, _PBKDF2_ITERATIONS)
    aad = _bundle_aad(BUNDLE_SCHEMA, BUNDLE_FORMAT_VERSION, MODE_ENCRYPTED)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    crypto_meta = {
        'kdf': 'pbkdf2-hmac-sha256',
        'iterations': _PBKDF2_ITERATIONS,
        'cipher': 'aes-256-gcm',
        'salt': base64.b64encode(salt).decode('ascii'),
        'nonce': base64.b64encode(nonce).decode('ascii'),
    }
    return crypto_meta, base64.b64encode(ciphertext).decode('ascii')


def _decrypt_payload(envelope: Mapping[str, Any], passphrase: str) -> dict[str, Any]:
    pwd = str(passphrase or '')
    if not pwd:
        raise ConnectionTransferError('请输入导出口令以解锁文件', code='PASSPHRASE_REQUIRED')
    crypto = envelope.get('crypto')
    ciphertext_b64 = envelope.get('ciphertext')
    if not isinstance(crypto, Mapping) or not isinstance(ciphertext_b64, str) or not ciphertext_b64:
        raise ConnectionTransferError('加密文件缺少必要的加密元数据', code='INVALID_ENCRYPTED_BUNDLE')
    if crypto.get('kdf') != 'pbkdf2-hmac-sha256' or crypto.get('cipher') != 'aes-256-gcm':
        raise ConnectionTransferError('不支持的加密算法格式', code='UNSUPPORTED_CIPHER')
    try:
        iterations = int(crypto.get('iterations') or 0)
    except (TypeError, ValueError):
        iterations = 0
    if not (_PBKDF2_MIN_ITERATIONS <= iterations <= _PBKDF2_MAX_ITERATIONS):
        raise ConnectionTransferError('加密参数异常，拒绝解密', code='INVALID_CRYPTO_PARAMS')
    try:
        salt = base64.b64decode(str(crypto.get('salt') or ''), validate=True)
        nonce = base64.b64decode(str(crypto.get('nonce') or ''), validate=True)
        ciphertext = base64.b64decode(ciphertext_b64, validate=True)
    except Exception as exc:
        raise ConnectionTransferError('加密数据格式损坏', code='CORRUPTED_CIPHERTEXT') from exc
    if len(salt) < 8 or len(nonce) != _NONCE_BYTES or len(ciphertext) < 16:
        raise ConnectionTransferError('加密数据长度无效', code='CORRUPTED_CIPHERTEXT')

    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise ConnectionTransferError('当前环境缺少解密组件（cryptography）', code='CRYPTO_UNAVAILABLE') from exc

    version = int(envelope.get('format_version') or BUNDLE_FORMAT_VERSION)
    schema = str(envelope.get('schema') or BUNDLE_SCHEMA)
    key = _derive_aead_key(pwd, salt, iterations)
    aad = _bundle_aad(schema, version, MODE_ENCRYPTED)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise ConnectionTransferError('解密失败：导出口令不正确或文件已被篡改', code='WRONG_PASSPHRASE') from exc
    except Exception as exc:
        raise ConnectionTransferError('解密失败：无法还原连接包内容', code='DECRYPT_FAILED') from exc

    try:
        data = json.loads(plaintext.decode('utf-8'), parse_constant=_reject_json_constant)
    except Exception as exc:
        raise ConnectionTransferError('解密后的内容不是有效的连接配置', code='INVALID_PAYLOAD') from exc
    if not isinstance(data, dict):
        raise ConnectionTransferError('解密后的连接包结构异常', code='INVALID_PAYLOAD')
    return data


# ── 展示摘要（供导出选择树与导入预览树复用） ────────────────────────────────


def _model_subtitle(item: Mapping[str, Any]) -> str:
    provider = str(item.get('provider') or 'intranet').strip().lower()
    protocol = str(item.get('api_protocol') or 'openai').strip().lower()
    proto_tag = 'DeepSeek' if provider == 'deepseek' else ('Anthropic' if protocol == 'anthropic' else 'OpenAI')
    model = str(item.get('model') or '').strip()
    url = str(item.get('base_url') or '').strip()
    parts = [p for p in (proto_tag, model, url) if p]
    return ' · '.join(parts)


def _db_subtitle(item: Mapping[str, Any]) -> str:
    dialect = str(item.get('dialect') or 'oracle').strip().upper()
    host = _strip_uri_credentials(str(item.get('host') or '').strip())
    port = item.get('port')
    database = str(item.get('database') or '').strip()
    env = str(item.get('environment') or '').strip()
    endpoint = host
    if host and port and '://' not in host:
        endpoint = f'{host}:{port}'
    if database:
        endpoint = f'{endpoint}/{database}' if endpoint else database
    parts = [p for p in (dialect, env, endpoint) if p]
    return ' · '.join(parts)


def _ssh_subtitle(item: Mapping[str, Any]) -> str:
    user = str(item.get('username') or '').strip()
    host = str(item.get('host') or '').strip()
    port = item.get('port', 22)
    group = str(item.get('group') or '').strip()
    target = f'{user}@{host}:{port}' if user and host else (f'{host}:{port}' if host else '')
    parts = [p for p in (group, target) if p]
    return ' · '.join(parts)


def list_exportable_connections(
    *,
    categories: Iterable[str] | None = None,
    adapters: StoreAdapters | None = None,
) -> dict[str, list[PreviewItem]]:
    """列出当前本机可供导出的连接摘要（永不返回任何明文密码/Token）。"""
    store = _resolve_adapters(adapters)
    wanted = tuple(c for c in (categories or ALL_CATEGORIES) if c in ALL_CATEGORIES)
    result: dict[str, list[PreviewItem]] = {cat: [] for cat in wanted}

    if CATEGORY_MODELS in wanted:
        catalog = store.load_models() or {}
        for item in catalog.get('items') or []:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get('id') or '').strip()
            if not item_id:
                continue
            result[CATEGORY_MODELS].append(PreviewItem(
                category=CATEGORY_MODELS,
                item_id=item_id,
                name=str(item.get('name') or item.get('model') or '未命名模型'),
                subtitle=_model_subtitle(item),
                has_credentials=bool(str(item.get('token') or '').strip()),
                conflict=False,
            ))

    if CATEGORY_DATABASES in wanted:
        for item in store.load_databases() or []:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get('id') or '').strip()
            if not item_id:
                continue
            has_cred = any(bool(str(item.get(k) or '').strip()) for k in _DB_ENCRYPTED_FIELDS) or _uri_has_password(str(item.get('host') or ''))
            result[CATEGORY_DATABASES].append(PreviewItem(
                category=CATEGORY_DATABASES,
                item_id=item_id,
                name=str(item.get('name') or item.get('host') or '未命名连接'),
                subtitle=_db_subtitle(item),
                has_credentials=has_cred,
                conflict=False,
            ))

    if CATEGORY_SSH_SERVERS in wanted:
        ssh_store = store.load_ssh_store() or {}
        for item in ssh_store.get('servers') or []:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get('id') or '').strip()
            if not item_id:
                continue
            has_cred = bool(str(item.get('password_token') or '').strip() or str(item.get('key_passphrase_token') or '').strip())
            result[CATEGORY_SSH_SERVERS].append(PreviewItem(
                category=CATEGORY_SSH_SERVERS,
                item_id=item_id,
                name=str(item.get('name') or item.get('host') or '未命名服务器'),
                subtitle=_ssh_subtitle(item),
                has_credentials=has_cred,
                conflict=False,
            ))

    return result


# ── 导出逻辑 ───────────────────────────────────────────────────────────────


def _prepare_model_for_export(item: Mapping[str, Any], *, include_secrets: bool, decrypt_fn: Callable[[str], str]) -> dict[str, Any]:
    row = deepcopy(dict(item))
    stored_token = str(row.get('token') or '')
    row.pop('_secrets', None)
    if include_secrets:
        plain_token = decrypt_fn(stored_token) if stored_token else ''
        row['token'] = ''
        if plain_token:
            row['_secrets'] = {'token': plain_token}
    else:
        row['token'] = ''
    return row


def _prepare_db_for_export(item: Mapping[str, Any], *, include_secrets: bool, decrypt_fn: Callable[[str], str]) -> dict[str, Any]:
    if not include_secrets:
        return _scrub_db_mapping(deepcopy(dict(item)))
    row = deepcopy(dict(item))
    row.pop('_secrets', None)
    secrets: dict[str, str] = {}
    for field_name in _DB_ENCRYPTED_FIELDS:
        raw_val = str(row.get(field_name) or '')
        if raw_val:
            plain = decrypt_fn(raw_val)
            if plain:
                secrets[field_name] = plain
        if field_name == 'password':
            row['password'] = ''
        elif field_name in row:
            row[field_name] = ''
    if secrets:
        row['_secrets'] = secrets
    return row


def _prepare_ssh_for_export(item: Mapping[str, Any], *, include_secrets: bool, decrypt_fn: Callable[[str], str]) -> dict[str, Any]:
    row = deepcopy(dict(item))
    row.pop('password', None)
    row.pop('key_passphrase', None)
    row.pop('passphrase', None)
    row.pop('_secrets', None)
    pwd_tok = str(row.get('password_token') or '')
    kp_tok = str(row.get('key_passphrase_token') or '')
    row['password_token'] = ''
    row['key_passphrase_token'] = ''
    if include_secrets:
        secrets: dict[str, str] = {}
        if pwd_tok:
            plain_pwd = decrypt_fn(pwd_tok)
            if plain_pwd:
                secrets['password'] = plain_pwd
        if kp_tok:
            plain_kp = decrypt_fn(kp_tok)
            if plain_kp:
                secrets['key_passphrase'] = plain_kp
        if secrets:
            row['_secrets'] = secrets
    return row


def build_export_bundle(
    *,
    categories: Iterable[str] | None = None,
    selected_ids: Mapping[str, Iterable[str]] | None = None,
    mode: str = MODE_SANITIZED,
    passphrase: str = '',
    adapters: StoreAdapters | None = None,
) -> dict[str, Any]:
    """构建导出包字典（不直接写磁盘，便于测试和复用）。"""
    if mode not in VALID_MODES:
        raise ConnectionTransferError(f'不支持的导出模式：{mode}', code='INVALID_MODE')
    include_secrets = (mode == MODE_ENCRYPTED)
    store = _resolve_adapters(adapters)
    wanted = [c for c in (categories or ALL_CATEGORIES) if c in ALL_CATEGORIES]
    if not wanted:
        raise ConnectionTransferError('请至少选择一类要导出的连接', code='NO_CATEGORIES')

    data: dict[str, Any] = {}
    counts: dict[str, int] = {}

    if CATEGORY_MODELS in wanted:
        catalog = store.load_models() or {}
        raw_items = [dict(x) for x in (catalog.get('items') or []) if isinstance(x, Mapping)]
        if selected_ids is not None and CATEGORY_MODELS in selected_ids:
            allow = {str(x) for x in selected_ids[CATEGORY_MODELS]}
            raw_items = [x for x in raw_items if str(x.get('id') or '') in allow]
        exported_models = [
            _prepare_model_for_export(item, include_secrets=include_secrets, decrypt_fn=store.decrypt_local)
            for item in raw_items
        ]
        active_id = str(catalog.get('active_model_id') or '')
        exported_ids = {str(x.get('id') or '') for x in exported_models}
        data[CATEGORY_MODELS] = {
            'active_model_id': active_id if active_id in exported_ids else '',
            'items': exported_models,
        }
        counts[CATEGORY_MODELS] = len(exported_models)

    if CATEGORY_DATABASES in wanted:
        raw_dbs = [dict(x) for x in (store.load_databases() or []) if isinstance(x, Mapping)]
        if selected_ids is not None and CATEGORY_DATABASES in selected_ids:
            allow = {str(x) for x in selected_ids[CATEGORY_DATABASES]}
            raw_dbs = [x for x in raw_dbs if str(x.get('id') or '') in allow]
        exported_dbs = [
            _prepare_db_for_export(item, include_secrets=include_secrets, decrypt_fn=store.decrypt_local)
            for item in raw_dbs
        ]
        data[CATEGORY_DATABASES] = {'items': exported_dbs}
        counts[CATEGORY_DATABASES] = len(exported_dbs)

    if CATEGORY_SSH_SERVERS in wanted:
        ssh_store = store.load_ssh_store() or {}
        raw_servers = [dict(x) for x in (ssh_store.get('servers') or []) if isinstance(x, Mapping)]
        raw_cats = [dict(x) for x in (ssh_store.get('categories') or []) if isinstance(x, Mapping)]
        if selected_ids is not None and CATEGORY_SSH_SERVERS in selected_ids:
            allow = {str(x) for x in selected_ids[CATEGORY_SSH_SERVERS]}
            raw_servers = [x for x in raw_servers if str(x.get('id') or '') in allow]
            used_cat_ids = {str(s.get('category_id') or '') for s in raw_servers}
            raw_cats = [c for c in raw_cats if str(c.get('id') or '') in used_cat_ids]
        exported_servers = [
            _prepare_ssh_for_export(item, include_secrets=include_secrets, decrypt_fn=store.decrypt_local)
            for item in raw_servers
        ]
        data[CATEGORY_SSH_SERVERS] = {
            'categories': deepcopy(raw_cats),
            'servers': exported_servers,
        }
        counts[CATEGORY_SSH_SERVERS] = len(exported_servers)

    total = sum(counts.values())
    if total <= 0:
        raise ConnectionTransferError('当前没有选中任何可导出的连接', code='EMPTY_EXPORT')

    envelope: dict[str, Any] = {
        'schema': BUNDLE_SCHEMA,
        'format_version': BUNDLE_FORMAT_VERSION,
        'exported_at': datetime.now().isoformat(timespec='seconds'),
        'mode': mode,
        'categories': [c for c in wanted if counts.get(c, 0) > 0],
        'counts': {c: n for c, n in counts.items() if n > 0},
    }
    if mode == MODE_ENCRYPTED:
        crypto_meta, ciphertext = _encrypt_payload(data, passphrase)
        envelope['crypto'] = crypto_meta
        envelope['ciphertext'] = ciphertext
    else:
        envelope['data'] = data
    return envelope


def export_connections_to_file(
    path: str,
    *,
    categories: Iterable[str] | None = None,
    selected_ids: Mapping[str, Iterable[str]] | None = None,
    mode: str = MODE_SANITIZED,
    passphrase: str = '',
    adapters: StoreAdapters | None = None,
) -> dict[str, Any]:
    """导出选中连接到文件并返回包元信息（不含密文/明文凭据）。"""
    bundle = build_export_bundle(
        categories=categories,
        selected_ids=selected_ids,
        mode=mode,
        passphrase=passphrase,
        adapters=adapters,
    )
    _atomic_write_json(path, bundle)
    return {
        'path': os.path.abspath(path),
        'mode': bundle['mode'],
        'categories': list(bundle['categories']),
        'counts': dict(bundle['counts']),
        'exported_at': bundle['exported_at'],
    }


# ── 导入检查、解锁与冲突预览 ────────────────────────────────────────────────


def _try_parse_claude_code_json(raw: Any, source_path: str) -> dict[str, Any] | None:
    """兼容直接导入 Claude Code settings.json 或 environmentVariables 数组。"""
    from tools.claude_code_import import _env_from_settings, profile_from_env

    env: dict[str, str] = {}
    if isinstance(raw, list):
        # 允许直接把 VS Code claudeCode.environmentVariables 的 JSON 数组保存为文件导入
        for row in raw:
            if isinstance(row, Mapping) and row.get('name'):
                env[str(row['name']).strip()] = str(row.get('value') or '').strip()
    elif isinstance(raw, Mapping):
        env = _env_from_settings(raw)
    if not env:
        return None
    profile = profile_from_env(env, source_path=source_path)
    if profile is None:
        return None
    model_item: dict[str, Any] = {
        'id': f'cc-{uuid.uuid4().hex[:10]}',
        'name': f'{profile.model or "内网模型"}（Claude Code 导入）',
        'provider': 'intranet',
        'api_protocol': 'anthropic',
        'enabled': True,
        'base_url': profile.base_url,
        'model': profile.model,
        'available_models': [profile.model] if profile.model else [],
        'token': '',
        'agent_capability': 'native_tools',
    }
    if profile.max_output_tokens:
        model_item['max_tokens'] = profile.max_output_tokens
    if profile.token:
        model_item['_secrets'] = {'token': profile.token}
    return {
        CATEGORY_MODELS: {
            'active_model_id': '',
            'items': [model_item],
        },
    }


def _extract_payload_models(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    section = payload.get(CATEGORY_MODELS)
    if isinstance(section, Mapping) and isinstance(section.get('items'), list):
        return [dict(x) for x in section['items'] if isinstance(x, Mapping)]
    if isinstance(section, list):
        return [dict(x) for x in section if isinstance(x, Mapping)]
    return []


def _extract_payload_databases(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    section = payload.get(CATEGORY_DATABASES)
    if isinstance(section, Mapping) and isinstance(section.get('items'), list):
        return [dict(x) for x in section['items'] if isinstance(x, Mapping)]
    if isinstance(section, list):
        return [dict(x) for x in section if isinstance(x, Mapping)]
    return []


def _extract_payload_ssh(payload: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    section = payload.get(CATEGORY_SSH_SERVERS)
    if isinstance(section, Mapping):
        servers = [dict(x) for x in (section.get('servers') or []) if isinstance(x, Mapping)]
        categories = [dict(x) for x in (section.get('categories') or []) if isinstance(x, Mapping)]
        return servers, categories
    if isinstance(section, list):
        return [dict(x) for x in section if isinstance(x, Mapping)], []
    return [], []


def _item_has_import_credentials(category: str, item: Mapping[str, Any]) -> bool:
    secrets = item.get('_secrets')
    if isinstance(secrets, Mapping) and any(str(v or '').strip() for v in secrets.values()):
        return True
    if category == CATEGORY_DATABASES and _uri_has_password(str(item.get('host') or '')):
        return True
    return False


def _find_model_match(item: Mapping[str, Any], existing_rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    item_id = str(item.get('id') or '').strip()
    name = str(item.get('name') or '').strip()
    for row in existing_rows:
        if item_id and str(row.get('id') or '') == item_id:
            return row, '同 ID 已存在'
    for row in existing_rows:
        if name and str(row.get('name') or '').strip() == name:
            return row, '同名配置已存在'
    return None, ''


def _find_db_match(item: Mapping[str, Any], existing_rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    item_id = str(item.get('id') or '').strip()
    name = str(item.get('name') or '').strip()
    dialect = str(item.get('dialect') or 'oracle').strip().lower()
    for row in existing_rows:
        if item_id and str(row.get('id') or '') == item_id:
            return row, '同 ID 已存在'
    for row in existing_rows:
        row_dialect = str(row.get('dialect') or 'oracle').strip().lower()
        if name and row_dialect == dialect and str(row.get('name') or '').strip() == name:
            return row, '同类同名连接已存在'
    return None, ''


def _find_ssh_match(item: Mapping[str, Any], existing_rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    item_id = str(item.get('id') or '').strip()
    name = str(item.get('name') or '').strip()
    host = str(item.get('host') or '').strip().lower()
    port = int(item.get('port') or 22) if str(item.get('port') or '').isdigit() else 22
    for row in existing_rows:
        if item_id and str(row.get('id') or '') == item_id:
            return row, '同 ID 已存在'
    for row in existing_rows:
        row_host = str(row.get('host') or '').strip().lower()
        row_port = int(row.get('port') or 22) if str(row.get('port') or '').isdigit() else 22
        if name and str(row.get('name') or '').strip() == name and row_host == host and row_port == port:
            return row, '同名同主机已存在'
    return None, ''


def _build_preview_items(payload: Mapping[str, Any], store: StoreAdapters) -> tuple[list[PreviewItem], dict[str, int]]:
    preview: list[PreviewItem] = []
    counts: dict[str, int] = {}

    models = _extract_payload_models(payload)
    if models:
        existing_models = list((store.load_models() or {}).get('items') or [])
        counts[CATEGORY_MODELS] = len(models)
        for idx, item in enumerate(models):
            item_id = str(item.get('id') or f'model-{idx}')
            match, reason = _find_model_match(item, existing_models)
            preview.append(PreviewItem(
                category=CATEGORY_MODELS,
                item_id=item_id,
                name=str(item.get('name') or item.get('model') or '未命名模型'),
                subtitle=_model_subtitle(item),
                has_credentials=_item_has_import_credentials(CATEGORY_MODELS, item),
                conflict=match is not None,
                conflict_reason=reason,
                existing_id=str(match.get('id') or '') if match else '',
                existing_name=str(match.get('name') or '') if match else '',
            ))

    databases = _extract_payload_databases(payload)
    if databases:
        existing_dbs = list(store.load_databases() or [])
        counts[CATEGORY_DATABASES] = len(databases)
        for idx, item in enumerate(databases):
            item_id = str(item.get('id') or f'db-{idx}')
            match, reason = _find_db_match(item, existing_dbs)
            preview.append(PreviewItem(
                category=CATEGORY_DATABASES,
                item_id=item_id,
                name=str(item.get('name') or item.get('host') or '未命名连接'),
                subtitle=_db_subtitle(item),
                has_credentials=_item_has_import_credentials(CATEGORY_DATABASES, item),
                conflict=match is not None,
                conflict_reason=reason,
                existing_id=str(match.get('id') or '') if match else '',
                existing_name=str(match.get('name') or '') if match else '',
            ))

    ssh_servers, _ssh_cats = _extract_payload_ssh(payload)
    if ssh_servers:
        existing_ssh = list((store.load_ssh_store() or {}).get('servers') or [])
        counts[CATEGORY_SSH_SERVERS] = len(ssh_servers)
        for idx, item in enumerate(ssh_servers):
            item_id = str(item.get('id') or f'ssh-{idx}')
            match, reason = _find_ssh_match(item, existing_ssh)
            preview.append(PreviewItem(
                category=CATEGORY_SSH_SERVERS,
                item_id=item_id,
                name=str(item.get('name') or item.get('host') or '未命名服务器'),
                subtitle=_ssh_subtitle(item),
                has_credentials=_item_has_import_credentials(CATEGORY_SSH_SERVERS, item),
                conflict=match is not None,
                conflict_reason=reason,
                existing_id=str(match.get('id') or '') if match else '',
                existing_name=str(match.get('name') or '') if match else '',
            ))

    return preview, counts


def inspect_bundle_file(
    path: str,
    *,
    passphrase: str = '',
    adapters: StoreAdapters | None = None,
) -> BundleInspection:
    """读取并检查导入文件。若为加密包且未传口令，返回 ``locked=True`` 供 UI 提示输入口令。"""
    raw = _read_json_file_strict(path)
    store = _resolve_adapters(adapters)

    if isinstance(raw, Mapping) and raw.get('schema') == BUNDLE_SCHEMA:
        version = raw.get('format_version')
        if type(version) is not int or version < 1 or version > BUNDLE_FORMAT_VERSION:
            raise ConnectionTransferError(f'不支持的连接包版本：{version}', code='UNSUPPORTED_VERSION')
        mode = str(raw.get('mode') or '').strip().lower()
        if mode not in VALID_MODES:
            raise ConnectionTransferError(f'连接包模式无效：{mode}', code='INVALID_MODE')
        exported_at = str(raw.get('exported_at') or '')
        declared_cats = tuple(c for c in (raw.get('categories') or ()) if c in ALL_CATEGORIES)
        declared_counts = {
            str(k): int(v)
            for k, v in (raw.get('counts') or {}).items()
            if str(k) in ALL_CATEGORIES and isinstance(v, int) and v >= 0
        }
        if mode == MODE_ENCRYPTED:
            if not passphrase:
                return BundleInspection(
                    source_path=os.path.abspath(path),
                    mode=MODE_ENCRYPTED,
                    locked=True,
                    format_version=version,
                    exported_at=exported_at,
                    source_kind='bundle',
                    categories=declared_cats,
                    counts=declared_counts,
                    raw_envelope=deepcopy(dict(raw)),
                    payload=None,
                    items=[],
                )
            payload = _decrypt_payload(raw, passphrase)
        else:
            payload = raw.get('data')
            if not isinstance(payload, Mapping):
                raise ConnectionTransferError('连接包缺少 data 字段', code='INVALID_PAYLOAD')
            payload = deepcopy(dict(payload))
        items, counts = _build_preview_items(payload, store)
        if not items:
            raise ConnectionTransferError('导入文件中没有任何有效的连接记录', code='EMPTY_IMPORT')
        return BundleInspection(
            source_path=os.path.abspath(path),
            mode=mode,
            locked=False,
            format_version=version,
            exported_at=exported_at,
            source_kind='bundle',
            categories=tuple(c for c in ALL_CATEGORIES if counts.get(c, 0) > 0),
            counts=counts,
            raw_envelope=deepcopy(dict(raw)),
            payload=payload,
            items=items,
        )

    # 兼容直接导入 Claude Code settings.json / environmentVariables JSON
    cc_payload = _try_parse_claude_code_json(raw, source_path=path)
    if cc_payload is not None:
        items, counts = _build_preview_items(cc_payload, store)
        return BundleInspection(
            source_path=os.path.abspath(path),
            mode=MODE_SANITIZED,
            locked=False,
            format_version=BUNDLE_FORMAT_VERSION,
            exported_at='',
            source_kind='claude_code',
            categories=(CATEGORY_MODELS,),
            counts=counts,
            raw_envelope={},
            payload=cc_payload,
            items=items,
        )

    raise ConnectionTransferError(
        '文件不是 PengTools 连接导出包，也不是可识别的 Claude Code 配置文件',
        code='UNRECOGNIZED_FILE',
    )


def unlock_bundle_inspection(
    inspection: BundleInspection,
    passphrase: str,
    *,
    adapters: StoreAdapters | None = None,
) -> BundleInspection:
    """用口令解锁加密连接包并返回带完整冲突预览的新 ``BundleInspection``。"""
    if not inspection.locked:
        return inspection
    if inspection.mode != MODE_ENCRYPTED or not inspection.raw_envelope:
        raise ConnectionTransferError('当前连接包无需解锁', code='NOT_LOCKED')
    payload = _decrypt_payload(inspection.raw_envelope, passphrase)
    store = _resolve_adapters(adapters)
    items, counts = _build_preview_items(payload, store)
    if not items:
        raise ConnectionTransferError('解密成功，但包内没有任何有效的连接记录', code='EMPTY_IMPORT')
    return BundleInspection(
        source_path=inspection.source_path,
        mode=inspection.mode,
        locked=False,
        format_version=inspection.format_version,
        exported_at=inspection.exported_at,
        source_kind=inspection.source_kind,
        categories=tuple(c for c in ALL_CATEGORIES if counts.get(c, 0) > 0),
        counts=counts,
        raw_envelope=inspection.raw_envelope,
        payload=payload,
        items=items,
    )


# ── 执行导入（合并、重命名、覆盖、凭据安全重加密） ────────────────────────────


def _dedupe_name(base: str, taken: set[str], suffix: str = '导入') -> str:
    clean = str(base or '').strip() or '未命名'
    candidate = f'{clean} ({suffix})'
    if candidate not in taken:
        return candidate
    n = 2
    while f'{clean} ({suffix} {n})' in taken:
        n += 1
    return f'{clean} ({suffix} {n})'


def _import_models(
    payload: Mapping[str, Any],
    *,
    selected: set[str] | None,
    conflict_policy: str,
    store: StoreAdapters,
) -> CategoryImportStats:
    from tools.intranet_llm import (
        IntranetLlmError,
        normalize_model_item,
        provider_for_config,
        validate_profile_base_url,
        validate_profile_config,
    )

    stats = CategoryImportStats()
    incoming = _extract_payload_models(payload)
    if not incoming:
        return stats

    catalog = deepcopy(store.load_models() or {'version': 1, 'active_model_id': '', 'items': []})
    rows: list[dict[str, Any]] = [dict(x) for x in (catalog.get('items') or []) if isinstance(x, Mapping)]
    taken_names = {str(r.get('name') or '').strip() for r in rows}
    taken_ids = {str(r.get('id') or '').strip() for r in rows}
    mutated = False

    for idx, raw in enumerate(incoming):
        raw_id = str(raw.get('id') or f'model-{idx}')
        if selected is not None and raw_id not in selected:
            continue
        item = deepcopy(dict(raw))
        secrets = item.pop('_secrets', None)
        plain_token = str(secrets.get('token') or '') if isinstance(secrets, Mapping) else ''
        item['token'] = ''

        try:
            normalized = normalize_model_item(item)
            provider = provider_for_config(normalized)
            normalized['provider'] = provider
            base_url = str(normalized.get('base_url') or '').strip()
            if base_url:
                validate_profile_base_url(base_url, provider)
            validate_profile_config(normalized, require_base_url=bool(normalized.get('enabled')))
        except IntranetLlmError as exc:
            stats.failed += 1
            stats.warnings.append(f'模型「{item.get("name") or raw_id}」校验未通过：{exc}')
            continue

        match, _reason = _find_model_match(normalized, rows)
        if match is not None:
            if conflict_policy == CONFLICT_SKIP:
                stats.skipped += 1
                continue
            if conflict_policy == CONFLICT_RENAME:
                new_id = f'model-{uuid.uuid4().hex[:10]}'
                while new_id in taken_ids:
                    new_id = f'model-{uuid.uuid4().hex[:10]}'
                normalized['id'] = new_id
                normalized['name'] = _dedupe_name(normalized['name'], taken_names)
                if plain_token:
                    normalized['token'] = store.encrypt_local(plain_token)
                rows.append(normalized)
                taken_ids.add(new_id)
                taken_names.add(normalized['name'])
                stats.renamed += 1
                mutated = True
                continue
            # CONFLICT_OVERWRITE
            target_idx = next(i for i, r in enumerate(rows) if r is match)
            old_name = str(match.get('name') or '').strip()
            normalized['id'] = str(match.get('id') or normalized['id'])
            # 确保不会和另一条记录重名
            other_names = {str(r.get('name') or '').strip() for i, r in enumerate(rows) if i != target_idx}
            if normalized['name'] in other_names:
                normalized['name'] = _dedupe_name(normalized['name'], other_names)
            if plain_token:
                normalized['token'] = store.encrypt_local(plain_token)
            else:
                # 脱敏导入覆盖已有记录时，保留同服务商本机已存 Token，避免误清空
                try:
                    prev_provider = provider_for_config(match)
                except IntranetLlmError:
                    prev_provider = None
                normalized['token'] = str(match.get('token') or '') if prev_provider == provider else ''
            normalized['created_at'] = str(match.get('created_at') or normalized.get('created_at') or '')
            rows[target_idx] = normalized
            taken_names.discard(old_name)
            taken_names.add(normalized['name'])
            stats.updated += 1
            mutated = True
        else:
            if not normalized.get('id') or normalized['id'] in taken_ids:
                normalized['id'] = f'model-{uuid.uuid4().hex[:10]}'
            if normalized['name'] in taken_names:
                normalized['name'] = _dedupe_name(normalized['name'], taken_names)
            if plain_token:
                normalized['token'] = store.encrypt_local(plain_token)
            rows.append(normalized)
            taken_ids.add(normalized['id'])
            taken_names.add(normalized['name'])
            stats.added += 1
            mutated = True

    if mutated:
        catalog['items'] = rows
        if not catalog.get('active_model_id') and rows:
            first_enabled = next((r['id'] for r in rows if r.get('enabled')), '')
            catalog['active_model_id'] = first_enabled or rows[0]['id']
        store.save_models(catalog)
    return stats


def _import_databases(
    payload: Mapping[str, Any],
    *,
    selected: set[str] | None,
    conflict_policy: str,
    store: StoreAdapters,
) -> CategoryImportStats:
    from tools.db_connect import DEFAULT_PORTS

    stats = CategoryImportStats()
    incoming = _extract_payload_databases(payload)
    if not incoming:
        return stats

    rows: list[dict[str, Any]] = [deepcopy(dict(x)) for x in (store.load_databases() or []) if isinstance(x, Mapping)]
    taken_ids = {str(r.get('id') or '').strip() for r in rows}
    taken_by_dialect: dict[str, set[str]] = {}
    for r in rows:
        d = str(r.get('dialect') or 'oracle').strip().lower()
        taken_by_dialect.setdefault(d, set()).add(str(r.get('name') or '').strip())
    mutated = False

    for idx, raw in enumerate(incoming):
        raw_id = str(raw.get('id') or f'db-{idx}')
        if selected is not None and raw_id not in selected:
            continue
        item = deepcopy(dict(raw))
        secrets = item.pop('_secrets', None)
        secrets_map = dict(secrets) if isinstance(secrets, Mapping) else {}

        # 绝不接收跨机残留的本地密文串
        for field_name in _DB_ENCRYPTED_FIELDS:
            if field_name in item:
                item[field_name] = _strip_local_cipher_blob(item.get(field_name))
                if field_name == 'password':
                    item['password'] = ''
                elif item[field_name] == '':
                    item.pop(field_name, None)

        dialect = str(item.get('dialect') or 'oracle').strip().lower() or 'oracle'
        item['dialect'] = dialect
        item['name'] = str(item.get('name') or item.get('host') or '未命名连接').strip() or '未命名连接'
        item['host'] = str(item.get('host') or '').strip()
        try:
            item['port'] = int(item.get('port') or DEFAULT_PORTS.get(dialect, 1521))
        except (TypeError, ValueError):
            item['port'] = DEFAULT_PORTS.get(dialect, 1521)
        item['database'] = str(item.get('database') or '').strip()
        item['username'] = str(item.get('username') or '').strip()
        item['id'] = str(item.get('id') or uuid.uuid4().hex)

        match, _reason = _find_db_match(item, rows)
        if match is not None:
            if conflict_policy == CONFLICT_SKIP:
                stats.skipped += 1
                continue
            if conflict_policy == CONFLICT_RENAME:
                new_id = uuid.uuid4().hex
                while new_id in taken_ids:
                    new_id = uuid.uuid4().hex
                item['id'] = new_id
                dialect_names = taken_by_dialect.setdefault(dialect, set())
                item['name'] = _dedupe_name(item['name'], dialect_names)
                for field_name in _DB_ENCRYPTED_FIELDS:
                    plain = str(secrets_map.get(field_name) or '')
                    if plain:
                        item[field_name] = store.encrypt_local(plain)
                    elif field_name == 'password':
                        item['password'] = ''
                rows.append(item)
                taken_ids.add(new_id)
                dialect_names.add(item['name'])
                stats.renamed += 1
                mutated = True
                continue
            # CONFLICT_OVERWRITE
            target_idx = next(i for i, r in enumerate(rows) if r is match)
            item['id'] = str(match.get('id') or item['id'])
            for field_name in _DB_ENCRYPTED_FIELDS:
                plain = str(secrets_map.get(field_name) or '')
                if plain:
                    item[field_name] = store.encrypt_local(plain)
                else:
                    # 脱敏导入覆盖时保留本机已保存的密码/传输凭据
                    prev_secret = str(match.get(field_name) or '')
                    if prev_secret:
                        item[field_name] = prev_secret
                    elif field_name == 'password':
                        item['password'] = ''
            rows[target_idx] = item
            taken_by_dialect.setdefault(dialect, set()).add(item['name'])
            stats.updated += 1
            mutated = True
        else:
            if item['id'] in taken_ids:
                item['id'] = uuid.uuid4().hex
            for field_name in _DB_ENCRYPTED_FIELDS:
                plain = str(secrets_map.get(field_name) or '')
                if plain:
                    item[field_name] = store.encrypt_local(plain)
                elif field_name == 'password':
                    item['password'] = ''
            rows.append(item)
            taken_ids.add(item['id'])
            taken_by_dialect.setdefault(dialect, set()).add(item['name'])
            stats.added += 1
            mutated = True

    if mutated:
        store.save_databases(rows)
    return stats


def _import_ssh_servers(
    payload: Mapping[str, Any],
    *,
    selected: set[str] | None,
    conflict_policy: str,
    store: StoreAdapters,
) -> CategoryImportStats:
    from tools.ops_ssh import UNCATEGORIZED_ID

    stats = CategoryImportStats()
    incoming_servers, incoming_cats = _extract_payload_ssh(payload)
    if not incoming_servers:
        return stats

    current = deepcopy(store.load_ssh_store() or {'categories': [], 'servers': []})
    categories: list[dict[str, Any]] = [dict(c) for c in (current.get('categories') or []) if isinstance(c, Mapping)]
    servers: list[dict[str, Any]] = [dict(s) for s in (current.get('servers') or []) if isinstance(s, Mapping)]

    # 合并分类：优先匹配已有分类名称或 ID，并建立 imported_cat_id -> local_cat_id 映射
    cat_by_id = {str(c.get('id') or ''): c for c in categories if c.get('id')}
    cat_by_name = {str(c.get('name') or '').strip(): str(c.get('id') or '') for c in categories if c.get('name')}
    cat_remap: dict[str, str] = {}
    for inc in incoming_cats:
        inc_id = str(inc.get('id') or '').strip()
        inc_name = str(inc.get('name') or '').strip()
        if not inc_id or inc_id == UNCATEGORIZED_ID:
            cat_remap[inc_id] = UNCATEGORIZED_ID
            continue
        if inc_name and inc_name in cat_by_name:
            cat_remap[inc_id] = cat_by_name[inc_name]
        elif inc_id in cat_by_id:
            cat_remap[inc_id] = inc_id
        elif inc_name:
            new_cid = inc_id if inc_id not in cat_by_id else uuid.uuid4().hex[:10]
            new_cat = {'id': new_cid, 'name': inc_name, 'sort': len(categories)}
            categories.append(new_cat)
            cat_by_id[new_cid] = new_cat
            cat_by_name[inc_name] = new_cid
            cat_remap[inc_id] = new_cid

    taken_ids = {str(s.get('id') or '').strip() for s in servers}
    taken_names = {str(s.get('name') or '').strip() for s in servers}
    mutated = False

    for idx, raw in enumerate(incoming_servers):
        raw_id = str(raw.get('id') or f'ssh-{idx}')
        if selected is not None and raw_id not in selected:
            continue
        item = deepcopy(dict(raw))
        secrets = item.pop('_secrets', None)
        secrets_map = dict(secrets) if isinstance(secrets, Mapping) else {}
        item.pop('password', None)
        item.pop('key_passphrase', None)
        item.pop('passphrase', None)
        item['password_token'] = ''
        item['key_passphrase_token'] = ''

        orig_cid = str(item.get('category_id') or '').strip()
        if orig_cid in cat_remap:
            item['category_id'] = cat_remap[orig_cid]
        elif orig_cid and orig_cid not in cat_by_id:
            # 若只有 group 名，交给 save_server_store 按 group 自动建分类
            item['category_id'] = ''

        plain_pwd = str(secrets_map.get('password') or '')
        plain_kp = str(secrets_map.get('key_passphrase') or '')

        match, _reason = _find_ssh_match(item, servers)
        if match is not None:
            if conflict_policy == CONFLICT_SKIP:
                stats.skipped += 1
                continue
            if conflict_policy == CONFLICT_RENAME:
                new_id = uuid.uuid4().hex[:12]
                while new_id in taken_ids:
                    new_id = uuid.uuid4().hex[:12]
                item['id'] = new_id
                item['name'] = _dedupe_name(str(item.get('name') or item.get('host') or '未命名'), taken_names)
                if plain_pwd:
                    item['password_token'] = store.encrypt_local(plain_pwd)
                if plain_kp:
                    item['key_passphrase_token'] = store.encrypt_local(plain_kp)
                servers.append(item)
                taken_ids.add(new_id)
                taken_names.add(item['name'])
                stats.renamed += 1
                mutated = True
                continue
            # CONFLICT_OVERWRITE
            target_idx = next(i for i, s in enumerate(servers) if s is match)
            item['id'] = str(match.get('id') or item.get('id') or uuid.uuid4().hex[:12])
            if plain_pwd:
                item['password_token'] = store.encrypt_local(plain_pwd)
            else:
                item['password_token'] = str(match.get('password_token') or '')
            if plain_kp:
                item['key_passphrase_token'] = store.encrypt_local(plain_kp)
            else:
                item['key_passphrase_token'] = str(match.get('key_passphrase_token') or '')
            servers[target_idx] = item
            taken_names.add(str(item.get('name') or '').strip())
            stats.updated += 1
            mutated = True
        else:
            sid = str(item.get('id') or '').strip()
            if not sid or sid in taken_ids:
                sid = uuid.uuid4().hex[:12]
            item['id'] = sid
            if plain_pwd:
                item['password_token'] = store.encrypt_local(plain_pwd)
            if plain_kp:
                item['key_passphrase_token'] = store.encrypt_local(plain_kp)
            servers.append(item)
            taken_ids.add(sid)
            taken_names.add(str(item.get('name') or '').strip())
            stats.added += 1
            mutated = True

    if mutated:
        store.save_ssh_store(servers, categories)
    return stats


def apply_bundle_import(
    inspection: BundleInspection,
    *,
    selected_ids: Mapping[str, Iterable[str]] | None = None,
    conflict_policy: str = CONFLICT_SKIP,
    adapters: StoreAdapters | None = None,
) -> ImportResult:
    """将已解锁的 ``BundleInspection`` 写入本机各连接存储。"""
    if inspection.locked or inspection.payload is None:
        raise ConnectionTransferError('连接包尚未解锁，请先输入口令解密', code='BUNDLE_LOCKED')
    if conflict_policy not in VALID_CONFLICT_POLICIES:
        raise ConnectionTransferError(f'无效的冲突策略：{conflict_policy}', code='INVALID_CONFLICT_POLICY')

    store = _resolve_adapters(adapters)
    payload = inspection.payload
    result = ImportResult(mode=inspection.mode)

    def _sel(cat: str) -> set[str] | None:
        if selected_ids is None:
            return None
        return {str(x) for x in selected_ids.get(cat, ())}

    # Each store commits independently. Preserve the outcome of each completed category.
    for category, importer in (
        (CATEGORY_MODELS, _import_models),
        (CATEGORY_DATABASES, _import_databases),
        (CATEGORY_SSH_SERVERS, _import_ssh_servers),
    ):
        if category not in inspection.categories:
            continue
        selected = _sel(category)
        if selected is not None and not selected:
            continue
        try:
            st = importer(payload, selected=selected, conflict_policy=conflict_policy, store=store)
        except Exception as exc:
            result.failed_categories.append(category)
            count = len(selected) if selected is not None else inspection.counts.get(category, 1)
            st = CategoryImportStats(failed=count)
            st.warnings.append(f'{category} 保存未确认（{type(exc).__name__}），请核对该类别后再重试。')
        result.stats[category] = st
        result.warnings.extend(st.warnings)

    return result


__all__ = [
    'ALL_CATEGORIES',
    'BUNDLE_FILE_EXT',
    'BUNDLE_FORMAT_VERSION',
    'BUNDLE_SCHEMA',
    'BundleInspection',
    'CATEGORY_DATABASES',
    'CATEGORY_MODELS',
    'CATEGORY_SSH_SERVERS',
    'CONFLICT_OVERWRITE',
    'CONFLICT_RENAME',
    'CONFLICT_SKIP',
    'CategoryImportStats',
    'ConnectionTransferError',
    'ImportResult',
    'MIN_PASSPHRASE_LENGTH',
    'MODE_ENCRYPTED',
    'MODE_SANITIZED',
    'PreviewItem',
    'StoreAdapters',
    'apply_bundle_import',
    'build_export_bundle',
    'export_connections_to_file',
    'inspect_bundle_file',
    'list_exportable_connections',
    'unlock_bundle_inspection',
]
