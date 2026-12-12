# -*- coding: utf-8 -*-
"""SQL 控制台：多方言连接（Oracle / MySQL / OceanBase / 达梦 / Redis / MongoDB）。

Oracle 瘦模式依赖 cryptography 的 pbkdf2 等子模块；打包时必须显式导入，否则 DPY-3016。
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from config import HARNESS_CONNECTIONS_FILE
from tools.db_contracts import DEFAULT_PORTS, DIALECTS, normalize_oceanbase_mode

# PyInstaller 静态分析扫不到 oracledb 内部 import，必须在本模块顶层拉齐。
try:
    from cryptography import x509  # noqa: F401
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: F401
    from cryptography.hazmat.primitives.asymmetric import padding  # noqa: F401
    from cryptography.hazmat.primitives.kdf import pbkdf2  # noqa: F401
    import encodings.idna  # noqa: F401
except Exception:
    pass
from tools.oracle_runtime import (
    OracleRuntimeError, ensure_oracle_client, load_oracle_paths, thick_required_message,
)
from tools.sql_guard import (
    classify_statement, is_read_query, leading_verb, redact_error, reject_reason,
    strip_sql_comments,
)
from tools.app_logging import get_logger, log_failure

logger = get_logger(__name__)

PAGE_SIZE = 20
MAX_ROWS = 2000  # Redis/Mongo 等非 SQL 路径保护；SQL 分页不再用它做总行上限
FETCH_CHUNK = 500
RESULT_BYTE_LIMIT = 50 * 1024 * 1024
CELL_MAX = 200

NOSQL = frozenset({'redis', 'mongodb'})
REDIS_AUTH_NONE = 'none'
REDIS_AUTH_PASSWORD = 'password'
REDIS_AUTH_ACL = 'acl'
MONGO_MECH_AUTO = 'auto'


class DbError(Exception):
    pass


def is_mongo_uri(host: str) -> bool:
    text = str(host or '').strip().lower()
    return text.startswith('mongodb://') or text.startswith('mongodb+srv://')


def normalize_redis_auth_mode(item: dict | None) -> str:
    """历史配置：有 username → acl；只有密码 → password；都没有 → none。"""
    data = item or {}
    raw = str(data.get('auth_mode') or '').strip().lower()
    if raw in (REDIS_AUTH_NONE, REDIS_AUTH_PASSWORD, REDIS_AUTH_ACL):
        return raw
    if str(data.get('username') or '').strip():
        return REDIS_AUTH_ACL
    if str(data.get('password') or '').strip():
        return REDIS_AUTH_PASSWORD
    return REDIS_AUTH_NONE


def redis_auth_kwargs(item: dict | None, password: str) -> dict[str, Any]:
    mode = normalize_redis_auth_mode(item)
    if mode == REDIS_AUTH_NONE:
        return {'username': None, 'password': None}
    if mode == REDIS_AUTH_PASSWORD:
        return {'username': None, 'password': password or None}
    username = str((item or {}).get('username') or '').strip() or None
    return {'username': username, 'password': password or None}


def normalize_redis_seed_nodes(item: dict | None) -> list[dict]:
    """Cluster seed 列表；旧配置仅 host/port 时视为单个 seed。"""
    data = item or {}
    result: list[dict] = []
    raw_seeds = data.get('seed_nodes')
    if isinstance(raw_seeds, list):
        for entry in raw_seeds:
            if not isinstance(entry, dict):
                continue
            host = str(entry.get('host') or '').strip()
            if not host:
                continue
            try:
                port = int(entry.get('port'))
            except (TypeError, ValueError) as exc:
                raise DbError(f'Redis 端口无效：{entry.get("port")!r}（须为 1–65535）') from exc
            if not 1 <= port <= 65535:
                raise DbError(f'Redis 端口无效：{port}（须为 1–65535）')
            result.append({'host': host, 'port': port})
    if result:
        return result
    host = str(data.get('host') or '').strip() or '127.0.0.1'
    try:
        port = int(data.get('port') or DEFAULT_PORTS.get('redis', 6379))
    except (TypeError, ValueError) as exc:
        raise DbError(f'Redis 端口无效：{data.get("port")!r}（须为 1–65535）') from exc
    if not 1 <= port <= 65535:
        raise DbError(f'Redis 端口无效：{port}（须为 1–65535）')
    return [{'host': host, 'port': port}]


def normalize_mongo_seed_nodes(item: dict | None) -> list[dict]:
    """MongoDB Cluster seed 列表；旧配置仅 host/port 时兼容为单个 seed。"""
    data = item or {}
    result: list[dict] = []
    raw_seeds = data.get('seed_nodes')
    if isinstance(raw_seeds, list):
        for entry in raw_seeds:
            if not isinstance(entry, dict):
                continue
            host = str(entry.get('host') or '').strip()
            if not host:
                continue
            try:
                port = int(entry.get('port'))
            except (TypeError, ValueError) as exc:
                raise DbError(f'MongoDB 端口无效：{entry.get("port")!r}（须为 1–65535）') from exc
            if not 1 <= port <= 65535:
                raise DbError(f'MongoDB 端口无效：{port}（须为 1–65535）')
            result.append({'host': host, 'port': port})
    if result:
        return result
    host = str(data.get('host') or '').strip() or '127.0.0.1'
    try:
        port = int(data.get('port') or DEFAULT_PORTS.get('mongodb', 27017))
    except (TypeError, ValueError) as exc:
        raise DbError(f'MongoDB 端口无效：{data.get("port")!r}（须为 1–65535）') from exc
    if not 1 <= port <= 65535:
        raise DbError(f'MongoDB 端口无效：{port}（须为 1–65535）')
    return [{'host': host, 'port': port}]


def mongo_auth_source(item: dict | None) -> str:
    data = item or {}
    explicit = str(data.get('auth_source') or '').strip()
    if explicit:
        return explicit
    database = str(data.get('database') or '').strip()
    if database:
        return database
    return 'admin'


def mongo_auth_mechanism(item: dict | None) -> str:
    raw = str((item or {}).get('auth_mechanism') or '').strip()
    if not raw or raw.lower() in (MONGO_MECH_AUTO, 'automatic', 'default'):
        return ''
    return raw


def _redis_error_message(exc: BaseException, auth_mode: str) -> str:
    text = redact_error(str(exc))
    low = text.lower()
    authish = (
        'invalid username-password' in low
        or 'user is disabled' in low
        or 'wrongpass' in low
        or 'noauth' in low
        or 'authentication required' in low
        or 'auth' in low and 'fail' in low
    )
    if authish:
        if auth_mode == REDIS_AUTH_ACL:
            return (
                'Redis 认证失败。\n'
                '当前认证模式：ACL 用户名 + 密码\n'
                '请确认用户名是否存在、是否启用，以及密码是否正确。\n'
                f'原始错误：{text}'
            )
        if auth_mode == REDIS_AUTH_PASSWORD:
            return (
                'Redis 认证失败。\n'
                '当前认证模式：仅密码\n'
                '该集群可能启用了 ACL 用户认证，请尝试选择“ACL 用户名 + 密码”。\n'
                f'原始错误：{text}'
            )
        return (
            'Redis 认证失败。\n'
            '当前认证模式：无认证\n'
            '服务器要求认证，请选择“仅密码”或“ACL 用户名 + 密码”。\n'
            f'原始错误：{text}'
        )
    return f'Redis 连接失败：{text}'


def clean_mongo_error_message(exc_or_text: BaseException | str) -> str:
    """清理 MongoDB 报错信息中的内部噪声（$clusterTime, lsid, signature, operationTime 等）。"""
    import re
    if isinstance(exc_or_text, BaseException):
        details = getattr(exc_or_text, 'details', None)
        if isinstance(details, dict):
            errmsg = str(details.get('errmsg') or '').strip()
            code = details.get('code')
            code_name = str(details.get('codeName') or '').strip()
            if errmsg:
                tag = f" (code {code}: {code_name})" if (code is not None and code_name) else (f" (code {code})" if code is not None else "")
                return f"{errmsg}{tag}"
        raw = str(exc_or_text)
    else:
        raw = str(exc_or_text or '')

    cleaned = redact_error(raw)
    cleaned = re.sub(r",?\s*['\"]?\$clusterTime['\"]?\s*:\s*\{[^{}]*(\{[^{}]*\}[^{}]*)*\}", "", cleaned)
    cleaned = re.sub(r",?\s*['\"]?operationTime['\"]?\s*:\s*(Timestamp\(.*?\)|['\"]?\d+['\"]?|\{[^{}]*\})", "", cleaned)
    cleaned = re.sub(r",?\s*['\"]?lsid['\"]?\s*:\s*\{[^{}]*\}", "", cleaned)
    cleaned = re.sub(r",?\s*['\"]?signature['\"]?\s*:\s*\{[^{}]*\}", "", cleaned)
    cleaned = re.sub(r",?\s*['\"]?topologyDescription['\"]?\s*:\s*<.*?>", "", cleaned)
    m_err = re.search(r"['\"]errmsg['\"]\s*:\s*['\"](.*?)['\"]", cleaned)
    m_code = re.search(r"['\"]code['\"]\s*:\s*(\d+)", cleaned)
    m_codename = re.search(r"['\"]codeName['\"]\s*:\s*['\"](.*?)['\"]", cleaned)
    if m_err:
        errmsg = m_err.group(1)
        code = m_code.group(1) if m_code else None
        cname = m_codename.group(1) if m_codename else None
        tag = f" (code {code}: {cname})" if (code and cname) else (f" (code {code})" if code else "")
        prefix = cleaned.split(", full error:")[0] if ", full error:" in cleaned else ""
        if prefix and prefix.strip() != errmsg.strip():
            return f"{prefix.strip()}: {errmsg}{tag}"
        return f"{errmsg}{tag}"
    return cleaned.strip()


def _mongo_error_message(exc: BaseException, item: dict | None = None) -> str:
    cleaned_err = clean_mongo_error_message(exc)
    code = getattr(exc, 'code', None)
    if code is None and hasattr(exc, 'details') and isinstance(exc.details, dict):
        code = exc.details.get('code')
    low = (str(exc) + ' ' + cleaned_err).lower()
    has_user = bool(item and str(item.get('username') or '').strip())

    safe_info = []
    if item:
        mode = str(item.get('mode') or 'standalone').strip().lower()
        if mode == 'cluster':
            try:
                seeds = normalize_mongo_seed_nodes(item)
                nodes_txt = ', '.join(f"{s.get('host')}:{s.get('port')}" for s in seeds)
                safe_info.append(f"集群节点：{nodes_txt}")
            except Exception:
                pass
        else:
            safe_info.append(f"主机端口：{item.get('host')}:{item.get('port')}")
        safe_info.append(f"认证库：{mongo_auth_source(item)}")
        mech = mongo_auth_mechanism(item)
        if mech:
            safe_info.append(f"认证机制：{mech}")
        rs = str(item.get('replica_set_name') or item.get('replicaSet') or '').strip()
        if rs:
            safe_info.append(f"ReplicaSet：{rs}")
    config_ctx = ('\n连接参数：' + ' | '.join(safe_info)) if safe_info else ''

    exc_type_name = type(exc).__name__
    try:
        import pymongo.errors as pyerrors
    except ImportError:
        pyerrors = None

    # 1. 认证错误 (code 18 / AuthenticationFailed)
    if code == 18 or 'authentication failed' in low or 'authenticationfailed' in low:
        return (
            f'[AUTH_ERROR] MongoDB 认证失败（AuthenticationFailed / code 18）。\n'
            '请核对用户名、密码、认证库（authSource）和认证机制。'
            f'{config_ctx}\n原始错误：{cleaned_err}'
        )

    # 2. 授权不足或未配置账号 (code 13 / Unauthorized / requires authentication)
    if code == 13 or 'unauthorized' in low or 'not authorized' in low or 'requires authentication' in low:
        if not has_user and 'requires authentication' in low:
            return (
                f'[AUTH_REQUIRED] MongoDB 服务器要求身份认证（Unauthorized / code 13）。\n'
                '当前连接未配置用户名与密码，请在连接设置中配置鉴权账号。'
                f'{config_ctx}\n原始错误：{cleaned_err}'
            )
        return (
            f'[AUTHZ_ERROR] MongoDB 授权不足（Unauthorized / code 13）。\n'
            '当前用户已通过认证，但对目标数据库或集合缺少操作权限（例如缺少 read 或 listCollections 角色）。'
            f'{config_ctx}\n原始错误：{cleaned_err}'
        )

    # 3. TLS/SSL 错误（优先于 ServerSelectionTimeout，因为底层证书/握手失败常被 PyMongo 包装为 ServerSelectionTimeoutError）
    is_tls = (
        'certificate_verify_failed' in low
        or 'ssl: certificate_verify_failed' in low
        or 'tlshandshakeerror' in low
        or 'sslerror' in low
        or 'certificate' in low
        or 'cert' in low
        or 'tls' in low
        or 'ssl' in low
    )
    if is_tls:
        return (
            f'[TLS_ERROR] MongoDB TLS/SSL 握手或证书验证失败。\n'
            f'{config_ctx}\n原始错误：{cleaned_err}'
        )

    # 4. 服务器选择超时 / 节点拓扑选择失败（在排除 TLS 之后）
    is_server_timeout = (
        (pyerrors is not None and isinstance(exc, getattr(pyerrors, 'ServerSelectionTimeoutError', ())))
        or exc_type_name == 'ServerSelectionTimeoutError'
        or 'serverselectiontimeouterror' in low
        or 'replicasetnoprimary' in low
        or 'no primary available for writes' in low
        or ('timed out' in low and ('server' in low or 'topology' in low or 'connection' in low))
    )
    if is_server_timeout:
        return (
            f'[SERVER_SELECTION_ERROR] MongoDB 服务器选择超时，无法连通目标节点或无可用主节点。\n'
            '请检查集群各节点主机名、IP、端口及网络链路是否通畅。'
            f'{config_ctx}\n原始错误：{cleaned_err}'
        )

    # 5. 副本集名称不匹配：仅在明确属于名称不匹配/非副本集成员时分类，不把全部包含 replicaset 的错误乱归类
    rs_mismatch = (
        'not a member of replica set' in low
        or 'does not match the replica set name' in low
        or 'replica set name does not match' in low
        or 'replica set configuration mismatch' in low
        or ('replicaset' in low and ('mismatch' in low or 'not a member' in low or 'different' in low))
    )
    if rs_mismatch:
        return (
            f'[REPLICA_SET_MISMATCH] MongoDB 副本集配置不匹配。\n'
            '请检查所填写的 ReplicaSet 名称是否与集群实际副本集名称一致，若连接 mongos 或分片集群请留空。'
            f'{config_ctx}\n原始错误：{cleaned_err}'
        )

    if 'invaliduri' in low or 'configurationerror' in low or 'invalid' in low:
        return (
            f'[INVALID_CONFIG] MongoDB 配置无效。\n'
            f'{config_ctx}\n原始错误：{cleaned_err}'
        )
    return f'MongoDB 连接失败：{cleaned_err}{config_ctx}'


def mongo_operation_error(
    exc: BaseException,
    item: dict | None = None,
    operation: str = 'operation',
    database: str = '',
    collection: str | None = None,
) -> DbError:
    """MongoDB 操作错误统一分类器，结构化输出并彻底剔除元数据噪声。"""
    cleaned_err = clean_mongo_error_message(exc)
    code = getattr(exc, 'code', None)
    if code is None and hasattr(exc, 'details') and isinstance(exc.details, dict):
        code = exc.details.get('code')
    low = (str(exc) + ' ' + cleaned_err).lower()
    has_user = bool(item and str(item.get('username') or '').strip())
    auth_src = mongo_auth_source(item) if item else (database or 'admin')

    ctx_parts = [f"操作：{operation}", f"目标数据库：{database or '未知'}"]
    if collection:
        ctx_parts.append(f"目标集合：{collection}")
    ctx_parts.append(f"认证库（authSource）：{auth_src}")
    ctx_str = '\n'.join(ctx_parts)

    # 1. 认证错误 (code 18)
    if code == 18 or 'authentication failed' in low or 'authenticationfailed' in low:
        return DbError(
            f"[AUTH_ERROR] MongoDB 认证失败（AuthenticationFailed / code 18）。\n"
            f"{ctx_str}\n"
            "建议：请核对用户名、密码、认证库（authSource）和认证机制。\n"
            f"诊断：{cleaned_err}"
        )

    # 2. 授权不足或未配置账号 (code 13)
    if code == 13 or 'unauthorized' in low or 'not authorized' in low or 'requires authentication' in low:
        if not has_user and 'requires authentication' in low:
            return DbError(
                f"[AUTH_REQUIRED] MongoDB 服务器要求身份认证（Unauthorized / code 13）。\n"
                f"{ctx_str}\n"
                "建议：当前连接未配置用户名与密码，请在连接设置中配置鉴权账号。\n"
                f"诊断：{cleaned_err}"
            )
        return DbError(
            f"[AUTHZ_ERROR] MongoDB 授权不足（Unauthorized / code 13）。\n"
            f"{ctx_str}\n"
            f"建议：当前账号已通过认证，但缺少对该目标库/集合的 {operation} 操作权限（如 read, readWrite 或 listCollections 角色）。请联系管理员赋权。\n"
            f"诊断：{cleaned_err}"
        )

    # 3. TLS/SSL 错误
    is_tls = any(k in low for k in ('certificate_verify_failed', 'tlshandshakeerror', 'sslerror', 'certificate', 'ssl', 'tls'))
    if is_tls:
        return DbError(
            f"[TLS_ERROR] MongoDB TLS/SSL 握手或证书验证失败。\n"
            f"{ctx_str}\n"
            f"诊断：{cleaned_err}"
        )

    # 4. 服务器选择超时 / 拓扑错误
    is_server_timeout = any(k in low for k in ('serverselectiontimeouterror', 'replicasetnoprimary', 'timed out', 'topology', 'connection reset', 'connection refused'))
    if is_server_timeout:
        return DbError(
            f"[SERVER_SELECTION_ERROR] MongoDB 服务器选择超时，无法连通目标节点或无可用主节点。\n"
            f"{ctx_str}\n"
            "建议：请检查各节点主机名、IP、端口及网络链路是否通畅。\n"
            f"诊断：{cleaned_err}"
        )

    # 5. 副本集名称不匹配
    if 'not a member of replica set' in low or 'does not match the replica set name' in low or 'replica set configuration mismatch' in low:
        return DbError(
            f"[REPLICA_SET_MISMATCH] MongoDB 副本集配置不匹配。\n"
            f"{ctx_str}\n"
            f"诊断：{cleaned_err}"
        )

    # 6. 通用操作错误
    return DbError(
        f"[MONGO_OPERATION_ERROR] MongoDB 操作「{operation}」失败。\n"
        f"{ctx_str}\n"
        f"诊断：{cleaned_err}"
    )


def _encrypt(plain: str) -> str:
    if not str(plain or ''):
        return ''
    from tools.secure_store import encrypt_secret
    return encrypt_secret(plain)


def _decrypt(token: str) -> str:
    if not str(token or ''):
        return ''
    from tools.secure_store import decrypt_secret
    return decrypt_secret(token)


_CONNECTION_STORE_REVISION_UNSPECIFIED = object()


def _connection_store_call(operation):
    """Run one persistence operation and expose only its stable error code."""
    from tools.data_center.connection_store import ConnectionStore, ConnectionStoreError

    try:
        return operation(ConnectionStore(HARNESS_CONNECTIONS_FILE))
    except ConnectionStoreError as exc:
        raise DbError(f'CONNECTION_STORE_{exc.code}') from None


def load_connections() -> list[dict]:
    snapshot = _connection_store_call(lambda store: store.load())
    return [dict(item) for item in snapshot.items]


def save_connections(
    items: list[dict],
    *,
    expected_revision: str | None | object = _CONNECTION_STORE_REVISION_UNSPECIFIED,
) -> list[dict]:
    """Save an authoritative full list; callers with a snapshot should pass its revision."""
    if expected_revision is _CONNECTION_STORE_REVISION_UNSPECIFIED:
        expected_revision = _connection_store_call(lambda store: store.load().revision)
    _connection_store_call(
        lambda store: store.save(items, expected_revision=expected_revision)
    )
    return items


def _normalize_connection_patch(data: dict, existing: dict | None, connection_id: str) -> dict:
    """Apply legacy defaults to new rows but never synthesize fields on a patch."""
    patch = dict(data)
    patch['id'] = connection_id
    is_new = existing is None

    if 'name' in patch or is_new:
        patch['name'] = str(patch.get('name') or '未命名连接').strip() or '未命名连接'
    if 'dialect' in patch or is_new:
        patch['dialect'] = str(patch.get('dialect') or 'oracle').strip().lower()
    dialect = str(patch.get('dialect') or (existing or {}).get('dialect') or 'oracle').strip().lower()
    if 'host' in patch or is_new:
        patch['host'] = str(patch.get('host') or '').strip()
    if 'port' in patch or is_new:
        try:
            patch['port'] = int(patch.get('port') or DEFAULT_PORTS.get(dialect, 1521))
        except (TypeError, ValueError):
            patch['port'] = DEFAULT_PORTS.get(dialect, 1521)
    if 'database' in patch or is_new:
        patch['database'] = str(patch.get('database') or '').strip()
    if 'username' in patch or is_new:
        patch['username'] = str(patch.get('username') or '').strip()
    return patch


def upsert_connection(
    item: dict,
    plain_password: str | None = None,
    *,
    password_action: str | None = None,
    expected_revision: str | None | object = _CONNECTION_STORE_REVISION_UNSPECIFIED,
) -> dict:
    if password_action not in (None, 'keep', 'replace', 'clear'):
        raise DbError('CONNECTION_CREDENTIAL_ACTION_INVALID')
    if password_action == 'replace' and not plain_password:
        raise DbError('CONNECTION_CREDENTIAL_REPLACEMENT_REQUIRED')
    data = dict(item)
    connection_id = str(data.get('id') or uuid.uuid4().hex)
    snapshot = _connection_store_call(lambda store: store.load())
    existing = next(
        (row for row in snapshot.items if str(row.get('id') or '') == connection_id),
        None,
    )
    patch = _normalize_connection_patch(data, existing, connection_id)

    if password_action == 'clear':
        patch['password'] = ''
    elif password_action == 'keep':
        patch.pop('password', None)
        if existing is None:
            patch['password'] = ''
    elif plain_password is not None and str(plain_password):
        try:
            patch['password'] = _encrypt(plain_password)
        except Exception:
            raise DbError('CONNECTION_CREDENTIAL_SAVE_FAILED') from None
    elif existing is not None:
        if patch.get('password') in (None, ''):
            patch.pop('password', None)
    elif 'password' not in patch:
        patch['password'] = ''

    if expected_revision is _CONNECTION_STORE_REVISION_UNSPECIFIED:
        expected_revision = snapshot.revision
    saved = _connection_store_call(
        lambda store: store.upsert(patch, expected_revision=expected_revision)
    )
    return next(
        dict(row) for row in saved.items
        if str(row.get('id') or '') == connection_id
    )


def delete_connection(
    conn_id: str,
    *,
    expected_revision: str | None | object = _CONNECTION_STORE_REVISION_UNSPECIFIED,
) -> None:
    if expected_revision is _CONNECTION_STORE_REVISION_UNSPECIFIED:
        expected_revision = _connection_store_call(lambda store: store.load().revision)
    _connection_store_call(
        lambda store: store.delete(str(conn_id or ''), expected_revision=expected_revision)
    )


def resolve_db_provider(item: dict | None) -> str:
    """显式解析数据库底层 provider，禁止 Oracle 与 OceanBase 混在模糊分支。"""
    dialect = str((item or {}).get('dialect') or 'oracle').strip().lower()
    if dialect == 'oceanbase':
        ob_mode = normalize_oceanbase_mode((item or {}).get('mode'))
        return 'oceanbase_oracle' if ob_mode == 'oracle' else 'oceanbase_mysql'
    if dialect == 'oracle':
        return 'oracle'
    if dialect == 'mysql':
        return 'mysql'
    return dialect


_OB_ORACLE_SCHEMA = re.compile(r'^[A-Za-z][A-Za-z0-9_$#]{0,127}$')


def oceanbase_oracle_schema_sql(schema: str) -> str:
    """Oracle 模式没有 MySQL database。连上后再切 CURRENT_SCHEMA。"""
    name = str(schema or '').strip()
    if not _OB_ORACLE_SCHEMA.fullmatch(name):
        raise DbError('Database/Schema 只能包含字母、数字、下划线、$ 和 #')
    quoted = '"' + name.replace('"', '""') + '"'
    return f'ALTER SESSION SET CURRENT_SCHEMA = {quoted}'


def escape_odbc_value(val: Any) -> str:
    """对 ODBC 连接串的属性值进行标准安全转义。
    若包含分号、花括号、等号或空格等保留字符，使用 {} 包裹并将内部的 } 转义为 }}。
    """
    s = str(val or '')
    # '#' 在 MariaDB/OceanBase ODBC 连接串里会开始注释，user@tenant#cluster 会被截成默认租户 sys。
    if any(c in s for c in (';', '{', '}', '=', ' ', '#')) or not s:
        return '{' + s.replace('}', '}}') + '}'
    return s


def _sanitize_odbc_error(text: str, plain_password: str | None = None) -> str:
    """清理 ODBC 异常信息中可能泄露的明文或转义密码。"""
    s = str(text or '')
    if plain_password:
        raw_pw = str(plain_password).strip()
        if raw_pw:
            escaped_pw = escape_odbc_value(raw_pw)
            if escaped_pw:
                s = s.replace(escaped_pw, '{***}')
            inner = raw_pw.replace('}', '}}')
            if inner:
                s = s.replace(inner, '***')
            s = s.replace(raw_pw, '***')
    # 正则匹配 ODBC 风格的 Password={...} 或 PWD={...}（支持花括号内包含分号与双花括号）
    s = re.sub(r'(?i)\b(Password|PWD)\s*=\s*\{[^\}]*(?:\}\}[^\}]*)*\}', r'\1={***}', s)
    return redact_error(s)


def translate_numeric_binds(sql: str, params: Any) -> tuple[str, Any]:
    """将 Oracle 风格的数字绑定参数 (:1, :2...) 转换为 pyodbc 支持的 qmark 风格 (?)。
    严格保证符合 python-oracledb 原生 positional 绑定契约：
    - 当 params 为 sequence (list/tuple) 时，占位符在 SQL 中出现的顺序与 params 元素一一对应，
      占位符标签数字不决定下标，重复出现的占位符消耗对应的序列参数项；
    - 当 params 为 dict 时，按占位符标签数字提取对应的值；
    - 忽略字符串字面量内部的冒号（如 ':1 not a bind' 或时间格式 '12:00:00'）；
    - 若 SQL 已是 qmark 格式且不包含 :1 风格数字绑定，直接透传。
    """
    if not params:
        return sql, params
    if '?' in sql and not re.search(r':[1-9]\d*\b', sql):
        return sql, params

    pattern = re.compile(r"('(?:''|[^'])*'|\"[^\"]*\")|:([1-9]\d*)\b")

    if isinstance(params, (list, tuple)):
        new_sql = pattern.sub(lambda m: m.group(1) if m.group(1) else '?', sql)
        return new_sql, tuple(params)

    if isinstance(params, dict):
        new_params = []
        def repl_dict(m: re.Match) -> str:
            if m.group(1):
                return m.group(1)
            key_str = m.group(2)
            key_int = int(key_str)
            if key_str in params:
                val = params[key_str]
            elif key_int in params:
                val = params[key_int]
            else:
                raise KeyError(f'Bind parameter :{key_str} not found in params dict')
            new_params.append(val)
            return '?'
        new_sql = pattern.sub(repl_dict, sql)
        return new_sql, tuple(new_params)

    return sql, params


class OceanBaseOdbcCursor:
    """pyodbc Cursor 的 DB-API 适配层：将 :1, :2 等数字绑定参数转换为 qmark 风格。"""

    def __init__(self, raw_cursor):
        self._cursor = raw_cursor

    def execute(self, sql: str, params: Any = None):
        if params is not None:
            translated_sql, translated_params = translate_numeric_binds(sql, params)
            return self._cursor.execute(translated_sql, translated_params)
        return self._cursor.execute(sql)

    def executemany(self, sql: str, seq_of_params):
        if seq_of_params:
            first = seq_of_params[0]
            translated_sql, _ = translate_numeric_binds(sql, first)
            new_seq = []
            for p in seq_of_params:
                _, tp = translate_numeric_binds(sql, p)
                new_seq.append(tp)
            return self._cursor.executemany(translated_sql, new_seq)
        return self._cursor.executemany(sql, seq_of_params)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def fetchmany(self, size: int | None = None):
        if size is not None:
            return self._cursor.fetchmany(size)
        return self._cursor.fetchmany()

    def close(self):
        return self._cursor.close()

    @property
    def description(self):
        return self._cursor.description

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name: str):
        return getattr(self._cursor, name)


class OceanBaseOdbcConnection:
    """pyodbc Connection 的包装层，生产统一提供适配 Cursor。"""

    def __init__(self, raw_conn, driver_name: str = 'OceanBase ODBC 2.0 Driver'):
        self._conn = raw_conn
        self.driver_name = driver_name
        self._driver_name = driver_name

    def cursor(self):
        return OceanBaseOdbcCursor(self._conn.cursor())

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def installed_odbc_drivers() -> list[str]:
    """返回当前进程能看见的 ODBC 驱动名称。失败时返回空列表。"""
    try:
        import pyodbc
        return [str(item).strip() for item in (pyodbc.drivers() or []) if str(item).strip()]
    except Exception as exc:
        logger.debug('DB_ODBC_DRIVERS_FAILED: %s', type(exc).__name__)
        return []


def configured_oceanbase_odbc_driver() -> str:
    """设置里指定的驱动名称。读失败或未配置时返回空串，表示自动匹配。"""
    try:
        from config import load_settings
        return str(load_settings().get('oceanbase_odbc_driver') or '').strip()
    except Exception as exc:
        log_failure(logger, 'DB_ODBC_SETTING_FAILED', exc, level=logging.WARNING)
        return ''


def oceanbase_odbc_driver_status(
    available_drivers: list[str] | None = None,
    preferred: str | None = None,
) -> tuple[str, list[str]]:
    """检测当前 Python 环境可见的 OceanBase ODBC 驱动。
    规则：
    1. 若设置或调用方指定了驱动名，只使用该精确名称；
    2. 否则首选精确匹配 'OceanBase ODBC 2.0 Driver'；
    3. 兼容包含 'oceanbase' 与 'odbc' 的名称（忽略大小写）；
    4. 若匹配到多个候选且无精确匹配，明确报错歧义，不随机挑选；
    5. 若未匹配到候选，报错提示安装驱动。
    返回 (selected_driver, all_drivers)。
    """
    if available_drivers is None:
        try:
            import pyodbc
            drivers = list(pyodbc.drivers() or [])
        except ImportError as exc:
            raise DbError('[PYODBC_REQUIRED] 当前 Python 环境缺少 pyodbc，请在运行环境中安装 pyodbc==5.3.0。') from exc
        except Exception:
            drivers = []
    else:
        drivers = list(available_drivers)

    preferred_name = str(preferred or '').strip()
    if preferred_name:
        if preferred_name in drivers:
            return preferred_name, drivers
        raise DbError(
            f'[ODBC_DRIVER_REQUIRED] 设置中的 OceanBase ODBC 驱动未安装：{preferred_name}\n'
            '请到「设置 → 数据库客户端」重新选择已安装的驱动，或先安装 OceanBase Connector/ODBC。'
        )

    if 'OceanBase ODBC 2.0 Driver' in drivers:
        return 'OceanBase ODBC 2.0 Driver', drivers

    candidates = [
        d for d in drivers
        if 'oceanbase' in d.lower() and 'odbc' in d.lower()
    ]
    if len(candidates) == 1:
        return candidates[0], drivers
    if len(candidates) > 1:
        raise DbError(
            f'[AMBIGUOUS_ODBC_DRIVER] 发现多个 OceanBase ODBC 驱动候选：{candidates}，无法自动确定，请在系统 ODBC 管理器中明确配置。'
        )

    import platform
    import sys
    arch = platform.machine() or ('x64' if sys.maxsize > 2**32 else 'x86')
    raise DbError(
        f'[ODBC_DRIVER_REQUIRED] 未检测到 Windows {arch} OceanBase Connector/ODBC。\n'
        '需要驱动：OceanBase ODBC 2.0 Driver\n'
        '安装后可在「设置 → 数据库客户端」选择实际驱动名称，再重新打开连接配置并测试。'
    )


def oceanbase_oracle_provider_status() -> dict:
    """提供纯 helper，供测试与设置页诊断复用，不包含任何凭据。"""
    try:
        import pyodbc
        pyodbc_available = True
        pyodbc_version = str(getattr(pyodbc, 'version', ''))
        try:
            drivers = list(pyodbc.drivers() or [])
        except Exception:
            drivers = []
    except ImportError:
        pyodbc_available = False
        pyodbc_version = ''
        drivers = []

    driver_name = ''
    driver_available = False
    status_code = 'PYODBC_REQUIRED'
    message = '当前 Python 环境缺少 pyodbc 库'

    if pyodbc_available:
        try:
            selected, _ = oceanbase_odbc_driver_status(
                drivers, preferred=configured_oceanbase_odbc_driver() or None,
            )
            driver_name = selected
            driver_available = True
            status_code = 'READY'
            message = f'已就绪（驱动：{selected}）'
        except DbError as exc:
            driver_available = False
            err_text = str(exc)
            if 'AMBIGUOUS_ODBC_DRIVER' in err_text:
                status_code = 'AMBIGUOUS_ODBC_DRIVER'
                message = '系统存在多个候选 OceanBase ODBC 驱动，无法自动决定'
            else:
                status_code = 'ODBC_DRIVER_REQUIRED'
                message = '系统未安装 OceanBase ODBC 驱动'

    return {
        'provider': 'odbc',
        'pyodbc_available': pyodbc_available,
        'pyodbc_version': pyodbc_version,
        'driver_available': driver_available,
        'driver': driver_name,
        'installed_drivers': drivers,
        'ready': bool(pyodbc_available and driver_available),
        'status_code': status_code,
        'message': message,
    }


def require_oceanbase_oracle_odbc_config(item: dict) -> None:
    """检查 OceanBase Oracle 配置是否已经过 ODBC Schema 语义显式确认。"""
    if (item or {}).get('oceanbase_oracle_provider') != 'odbc':
        host = str((item or {}).get('host') or '').strip()
        port = str((item or {}).get('port') or DEFAULT_PORTS.get('oceanbase', 2883))
        db = str((item or {}).get('database') or '').strip()
        ctx = f"\n连接目标：{host}:{port}/{db} | Provider：oceanbase_oracle (ODBC)"
        raise DbError(
            f"[ODBC_SCHEMA_CONFIRM_REQUIRED] 当前 OceanBase (Oracle 模式) 连接尚未确认 Database/Schema 语义。{ctx}\n"
            "说明：旧版本 OceanBase Oracle 的 Database 字段曾用于保存 SID 或服务名；\n"
            "在 Windows ODBC provider 中，Database 表示要访问的目标 Schema。\n"
            "处理建议：请在连接管理器中打开“编辑连接”，确认 Database/Schema 后重新保存，然后再发起连接。"
        )


def _oceanbase_oracle_error_message(exc: BaseException, item: dict | None = None, plain_password: str | None = None) -> str:
    raw_text = str(exc)
    text = _sanitize_odbc_error(raw_text, plain_password=plain_password)
    low = text.lower()
    host = (item or {}).get('host') or ''
    port = (item or {}).get('port') or ''
    db = (item or {}).get('database') or ''
    ctx = f"\n连接目标：{host}:{port}/{db} | Provider：oceanbase_oracle (ODBC)"

    # 1. 优先判定传输层报文完整性故障（如 ORA-12569，即使带有 08S01 等网络 SQLSTATE 状态码也优先归类）
    if 'ora-12569' in low or 'packet checksum failure' in low or 'checksum' in low:
        return (
            f'[TRANSPORT / TNS PACKET INTEGRITY] OceanBase (Oracle 模式) 传输层报文校验失败（ORA-12569）。'
            f'{ctx}\n'
            '排查建议：客户端与目标 OceanBase/OBProxy 之间的底层网络或报文校验不匹配，请检查网络中间代理或路由环境。'
        )

    sqlstate = ''
    if hasattr(exc, 'args') and exc.args and isinstance(exc.args[0], str):
        sqlstate = exc.args[0].strip().upper()
    if not sqlstate:
        m = re.search(r'\[([0-9A-Z]{5})\]', text)
        if m:
            sqlstate = m.group(1).upper()

    if sqlstate in ('IM002', 'IM003') or 'im002' in low or 'im003' in low or 'data source name not found' in low:
        return (
            f'[ODBC_DRIVER_REQUIRED] OceanBase (Oracle 模式) 驱动未安装或配置错误（SQLSTATE: {sqlstate or "IM002"}）。'
            f'{ctx}\n'
            '原因：系统 ODBC 管理器中未找到指定的 OceanBase ODBC 驱动。\n'
            '排查建议：请安装与当前 Python 架构一致的 Windows x64 OceanBase Connector/ODBC（首选驱动名：OceanBase ODBC 2.0 Driver）。'
        )
    if sqlstate in ('28000', '42000') and ('access denied' in low or '1045' in low or 'invalid authorization' in low or 'login failed' in low):
        hint = '请核对用户名格式（user@租户#集群）和密码。'
        if '@sys' in low:
            hint = (
                '服务器收到的是 @sys 租户。用户名里的 #集群 不能被截掉，'
                '应完整填写为 用户@租户#集群，例如 INTAUTOCORE@INT_AUTOCORE#obdemo。'
                'Database/Schema 只填库名，不要拿它代替租户。'
            )
        return (
            f'[AUTH_ERROR] OceanBase (Oracle 模式) 认证失败（用户名或密码错误，SQLSTATE: {sqlstate}）。'
            f'{ctx}\n'
            f'排查建议：{hint}'
        )
    if sqlstate == '28000' or '28000' in low or 'invalid authorization' in low or 'login failed' in low:
        return (
            f'[AUTH_ERROR] OceanBase (Oracle 模式) 认证失败（用户名或密码错误，SQLSTATE: 28000）。'
            f'{ctx}\n'
            '排查建议：请核对用户名格式（user 或 user@tenant#cluster）与连接密码。'
        )
    if sqlstate in ('08001', '08004', '08S01') or '08001' in low or '08004' in low or '08s01' in low or 'could not connect' in low or 'connection refused' in low:
        return (
            f'[NETWORK / CONNECTION_ERROR] OceanBase (Oracle 模式) 无法建立网络连接（SQLSTATE: {sqlstate or "08001"}）。'
            f'{ctx}\n'
            '排查建议：请检查目标主机地址与端口是否可达，以及目标 OceanBase/OBProxy 监听服务是否正常。'
        )
    if sqlstate in ('HYT00', 'HYT01') or 'hyt00' in low or 'hyt01' in low or 'timeout' in low:
        return (
            f'[TIMEOUT] OceanBase (Oracle 模式) 连接或查询超时（SQLSTATE: {sqlstate or "HYT00"}）。'
            f'{ctx}\n'
            '排查建议：网络链路延迟过高或目标服务端响应超时，请检查网络质量及服务负载。'
        )

    return f'[ODBC_ERROR] OceanBase (Oracle 模式) 操作失败：{text}{ctx}'


def _connect_oceanbase_oracle(item: dict, plain_password: str | None = None):
    # Oracle 模式固定走 Windows ODBC。Java Agent 需要 Java 21，不作为连接通道。
    require_oceanbase_oracle_odbc_config(item)

    try:
        import pyodbc
    except ImportError as exc:
        raise DbError('[PYODBC_REQUIRED] 当前 Python 环境缺少 pyodbc，请在运行环境中安装 pyodbc==5.3.0。') from exc

    host = str(item.get('host') or '').strip()
    if not host:
        raise DbError('主机地址不能为空')
    try:
        port = int(item.get('port') or DEFAULT_PORTS.get('oceanbase', 2883))
    except (TypeError, ValueError):
        port = 2883
    database = str(item.get('database') or '').strip()
    if not database:
        raise DbError('Database/Schema 不能为空')
    username = str(item.get('username') or '').strip()
    if not username:
        raise DbError('用户名不能为空')
    password = plain_password if plain_password is not None else _decrypt(str(item.get('password') or ''))

    driver_name, _ = oceanbase_odbc_driver_status(
        preferred=configured_oceanbase_odbc_driver() or None,
    )

    # 根据官方 OceanBase Connector/ODBC Windows DSN-less 规范构建连接串：
    # Option=3 follows OceanBase official Windows ODBC example and selects TCP/IP connection mode.
    # Database= 会被驱动当成 MySQL 库名。Oracle 模式里 Schema 不是库，连上后再切换。
    conn_str = (
        f"Driver={{{driver_name}}};"
        f"Server={escape_odbc_value(host)};"
        f"Port={port};"
        f"User={escape_odbc_value(username)};"
        f"Password={escape_odbc_value(password)};"
        "Option=3"
    )

    try:
        raw_conn = pyodbc.connect(conn_str, timeout=8, autocommit=False)
        try:
            raw_conn.timeout = 20
        except Exception:
            pass
    except Exception as exc:
        msg = _oceanbase_oracle_error_message(exc, item, plain_password=password)
        raise DbError(msg) from exc
    try:
        setup = raw_conn.cursor()
        setup.execute(oceanbase_oracle_schema_sql(database))
        setup.close()
    except Exception as exc:
        try:
            raw_conn.close()
        except Exception:
            pass
        raise DbError(
            f'已连上 OceanBase，但无法切换 Schema {database}：{exc}'
        ) from exc
    return OceanBaseOdbcConnection(raw_conn, driver_name=driver_name)


def _connect_oracle(item: dict, plain_password: str | None = None):
    try:
        import oracledb
    except ImportError as exc:
        raise DbError('未安装 oracledb，请安装依赖后重试') from exc

    host = str(item.get('host') or '').strip()
    try:
        port = int(item.get('port') or DEFAULT_PORTS.get('oracle', 1521))
    except (TypeError, ValueError):
        port = 1521
    database = str(item.get('database') or '').strip()
    username = str(item.get('username') or '').strip()
    password = plain_password if plain_password is not None else _decrypt(str(item.get('password') or ''))

    oracle_conf = load_oracle_paths()
    try:
        ensure_oracle_client(
            oracle_conf['mode'],
            lib_dir=oracle_conf['lib_dir'],
            home=oracle_conf['home'],
            oci_lib=oracle_conf['oci_lib'],
        )
    except OracleRuntimeError as exc:
        raise DbError(str(exc)) from exc

    dsn = database if ('/' in database or ':' in database) else f'{host}:{port}/{database}'
    try:
        return oracledb.connect(user=username, password=password, dsn=dsn)
    except Exception as exc:
        text = redact_error(str(exc))
        if 'DPY-3010' in text:
            raise DbError(thick_required_message(text)) from exc
        if 'DPY-3016' in text or 'pbkdf2' in text:
            raise DbError(
                'Oracle 瘦模式缺少 cryptography（pbkdf2）。请换用最新离线安装包；'
                '或本机已装 Instant Client 时，到设置的 Oracle 兼容中指定主目录和 oci.dll 后重启。'
                f' 原始错误：{text}'
            ) from exc
        raise DbError(f'Oracle 连接失败：{text}') from exc


def open_connection(item: dict, plain_password: str | None = None):
    dialect = str(item.get('dialect') or 'oracle').lower()
    password = str(plain_password) if plain_password is not None else _decrypt(item.get('password') or '')
    host = str(item.get('host') or '').strip()
    try:
        port = int(item.get('port') or DEFAULT_PORTS.get(dialect, 1521))
    except (TypeError, ValueError):
        port = DEFAULT_PORTS.get(dialect, 1521)
    database = str(item.get('database') or '').strip()
    username = str(item.get('username') or '').strip()
    provider = resolve_db_provider(item)

    if provider == 'oceanbase_oracle':
        return _connect_oceanbase_oracle(item, plain_password=password)
    if provider == 'oracle':
        return _connect_oracle(item, plain_password=password)
    if provider in ('oceanbase_mysql', 'mysql'):
        try:
            import pymysql
        except ImportError as exc:
            raise DbError('未安装 pymysql，请安装依赖后重试') from exc
        try:
            return pymysql.connect(
                host=host, port=port, user=username, password=password,
                database=database or None, charset='utf8mb4',
                connect_timeout=8, read_timeout=20, write_timeout=20,
                cursorclass=pymysql.cursors.Cursor,
            )
        except Exception as exc:
            label = 'OceanBase (MySQL 模式)' if dialect == 'oceanbase' else 'MySQL'
            raise DbError(f'{label} 连接失败：{exc}') from exc
    if dialect == 'dameng':
        try:
            import dmPython
        except ImportError as exc:
            raise DbError('未安装达梦驱动 dmPython。可在本机安装达梦 Python 驱动后再连。') from exc
        try:
            return dmPython.connect(user=username, password=password, server=f'{host}:{port}', schema=database or None)
        except Exception as exc:
            raise DbError(f'达梦连接失败：{exc}') from exc
    if dialect == 'redis':
        try:
            import redis
        except ImportError as exc:
            raise DbError('未安装 redis，请安装依赖后重试') from exc
        db_index = 0
        try:
            db_index = int(database or 0)
        except ValueError:
            db_index = 0
        mode = str(item.get('mode') or 'standalone').strip().lower()
        auth_mode = normalize_redis_auth_mode(item)
        auth = redis_auth_kwargs(item, password)
        try:
            seeds = normalize_redis_seed_nodes(item)
            if mode == 'cluster':
                try:
                    from redis.cluster import ClusterNode, RedisCluster as ClusterClient
                    nodes = [ClusterNode(seed['host'], seed['port']) for seed in seeds]
                    client = ClusterClient(
                        startup_nodes=nodes,
                        decode_responses=False,
                        socket_connect_timeout=8,
                        **auth,
                    )
                except ImportError:
                    first = seeds[0]
                    client = redis.RedisCluster(
                        host=first['host'],
                        port=first['port'],
                        decode_responses=False,
                        socket_connect_timeout=8,
                        **auth,
                    )
            else:
                first = seeds[0]
                client = redis.Redis(
                    host=first['host'],
                    port=first['port'],
                    db=db_index,
                    decode_responses=False,
                    socket_connect_timeout=8,
                    **auth,
                )
            client.ping()
            return client
        except DbError:
            raise
        except Exception as exc:
            raise DbError(_redis_error_message(exc, auth_mode)) from exc
    if dialect == 'mongodb':
        try:
            from pymongo import MongoClient
        except ImportError as exc:
            raise DbError('未安装 pymongo，请安装依赖后重试') from exc
        raw_host = str(host or '').strip()
        mongo_mode = str(item.get('mode') or 'standalone').strip().lower()
        try:
            if is_mongo_uri(raw_host):
                client = MongoClient(raw_host, serverSelectionTimeoutMS=8000)
                client.admin.command('ping')
                return client[database or 'admin']
            if not database:
                raise DbError('MongoDB 请填写库名')
            if mongo_mode == 'cluster':
                seeds = normalize_mongo_seed_nodes(item)
                host_list = [f"{s['host']}:{s['port']}" for s in seeds]
                kwargs: dict[str, Any] = {
                    'host': host_list,
                    'directConnection': False,
                    'serverSelectionTimeoutMS': 8000,
                }
                replica_set = str(item.get('replica_set_name') or item.get('replicaSet') or '').strip()
                if replica_set:
                    kwargs['replicaSet'] = replica_set
            else:
                kwargs: dict[str, Any] = {
                    'host': raw_host or '127.0.0.1',
                    'port': port,
                    'serverSelectionTimeoutMS': 8000,
                }
            if username:
                kwargs['username'] = username
                kwargs['password'] = password
                kwargs['authSource'] = mongo_auth_source(item)
                mechanism = mongo_auth_mechanism(item)
                if mechanism:
                    kwargs['authMechanism'] = mechanism
            client = MongoClient(**kwargs)
            client.admin.command('ping')
            return client[database]
        except DbError:
            raise
        except Exception as exc:
            raise DbError(_mongo_error_message(exc, item)) from exc
    raise DbError(f'不支持的数据库类型：{dialect}')


def probe_connection(item: dict, plain_password: str | None = None) -> dict:
    """测试当前输入能否连通；不写入配置。"""
    dialect = str(item.get('dialect') or '').lower()
    conn = open_connection(item, plain_password=plain_password)
    try:
        if dialect == 'redis':
            from tools.db_redis_ops import redis_server_info
            info = redis_server_info(conn)
            mode = str(item.get('mode') or 'standalone')
            node = ''
            nodes = info.get('nodes') or []
            if nodes:
                first = nodes[0]
                node = f"{first.get('host', '')}:{first.get('port', '')}"
            else:
                seeds = normalize_redis_seed_nodes(item)
                node = f"{seeds[0]['host']}:{seeds[0]['port']}"
            summary = (
                f"模式：{'Cluster' if mode == 'cluster' else 'Standalone'}\n"
                f"Redis 版本：{info.get('redis_version') or info.get('version') or '未知'}\n"
                f"成功节点：{node or '本机连接'}"
            )
            return {'ok': True, 'summary': summary, 'info': info}
        if dialect == 'mongodb':
            client = getattr(conn, 'client', None) or conn
            target_database = str(item.get('database') or '').strip()
            probe_db_name = target_database or 'admin'
            target_db = conn if (hasattr(conn, 'command') and getattr(conn, 'name', '') == probe_db_name) else client[probe_db_name]

            # 1. ping 校验网络基础连通性
            try:
                target_db.command('ping')
            except Exception:
                client.admin.command('ping')

            # 2. 深入探测目标库集合操作能力：任何异常必须 FAIL，杜绝虚假成功
            try:
                cols = target_db.list_collection_names()
                meta_info = f'，集合数：{len(cols)}'
            except Exception as probe_err:
                raise mongo_operation_error(
                    probe_err,
                    item=item,
                    operation='listCollections',
                    database=probe_db_name,
                ) from probe_err

            # 3. 补充可访问数据库数（展示信息，若受限不影响连接成功）
            try:
                dbs = client.list_database_names()
                meta_info += f'，可访问数据库数：{len(dbs)}'
            except Exception as exc:
                log_failure(logger, 'DB_PROBE_LIST_DATABASES_FAILED', exc, level=logging.WARNING)
            mode = str(item.get('mode') or 'standalone').strip().lower()
            auth_src = mongo_auth_source(item)
            auth_mech = mongo_auth_mechanism(item) or '默认'
            replica_set = str(item.get('replica_set_name') or item.get('replicaSet') or '').strip()
            if mode == 'cluster':
                seeds = normalize_mongo_seed_nodes(item)
                nodes_str = ', '.join(f"{s['host']}:{s['port']}" for s in seeds)
                summary_lines = [
                    'MongoDB 集群连接成功',
                    f'模式：Cluster（节点数：{len(seeds)}）',
                    f'集群节点：{nodes_str}',
                    f'目标库：{item.get("database") or "admin"}{meta_info}',
                    f'认证库：{auth_src} | 机制：{auth_mech}',
                ]
                if replica_set:
                    summary_lines.append(f'ReplicaSet：{replica_set}')
            else:
                summary_lines = [
                    'MongoDB 连接成功',
                    f'模式：Standalone',
                    f'地址：{item.get("host") or "127.0.0.1"}:{item.get("port") or 27017}',
                    f'目标库：{item.get("database") or "admin"}{meta_info}',
                    f'认证库：{auth_src} | 机制：{auth_mech}',
                ]
            return {'ok': True, 'summary': '\n'.join(summary_lines)}
        provider = resolve_db_provider(item)
        if provider == 'oceanbase_oracle':
            cursor = conn.cursor()
            try:
                cursor.execute('SELECT 1 FROM DUAL')
                cursor.fetchone()
                cursor.execute("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'), SYS_CONTEXT('USERENV', 'SESSION_USER') FROM DUAL")
                row = cursor.fetchone()
                current_schema = row[0] if row else ''
                current_user = row[1] if row and len(row) > 1 else ''
                cursor.execute("SELECT COUNT(*) FROM USER_TABLES")
                cnt_row = cursor.fetchone()
                tbl_cnt = cnt_row[0] if cnt_row else 0
            except Exception as exc:
                msg = _oceanbase_oracle_error_message(exc, item)
                raise DbError(msg) from exc
            finally:
                try:
                    cursor.close()
                except Exception:
                    pass
            driver_name = getattr(conn, 'driver_name', '') or getattr(conn, '_driver_name', '') or 'OceanBase ODBC 2.0 Driver'
            summary = (
                'OceanBase (Oracle 模式) 连接与业务验证成功\n'
                'Provider: OceanBase ODBC\n'
                f'Driver: {driver_name}\n'
                f'目标 Schema：{item.get("database") or current_schema or current_user or "默认"}\n'
                f'当前用户：{current_user or item.get("username")}\n'
                f'用户表数量：{tbl_cnt}'
            )
            return {'ok': True, 'summary': summary}
        if provider == 'oracle':
            cursor = conn.cursor()
            try:
                cursor.execute('SELECT 1 FROM DUAL')
                cursor.fetchone()
                cursor.execute("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM DUAL")
                row = cursor.fetchone()
                current_schema = row[0] if row else ''
            finally:
                try:
                    cursor.close()
                except Exception:
                    pass
            return {'ok': True, 'summary': f'Oracle 连接与业务验证成功，Schema：{current_schema or item.get("database") or "默认"}'}
        return {'ok': True, 'summary': '连接成功'}
    finally:
        close_connection(conn)


def close_connection(conn) -> None:
    if conn is None:
        return
    client = getattr(conn, 'client', None)
    if client is not None and client is not conn:
        try:
            client.close()
            return
        except Exception:
            pass
    try:
        conn.close()
    except Exception:
        pass


def _cursor(conn):
    return conn.cursor()


def list_tables(conn, dialect: str) -> list[str]:
    dialect = (dialect or 'oracle').lower()
    if dialect == 'redis':
        return _redis_list_keys(conn, limit=80)
    if dialect == 'mongodb':
        try:
            return sorted(str(name) for name in conn.list_collection_names())
        except Exception as exc:
            raise DbError(f'读取集合失败：{exc}') from exc
    cur = _cursor(conn)
    try:
        if dialect == 'mysql':
            try:
                cur.execute('SHOW TABLES')
                rows = cur.fetchall() or []
                return [str(row[0]) for row in rows if row]
            except Exception:
                cur.execute(
                    "SELECT CONCAT(TABLE_SCHEMA, '.', TABLE_NAME) FROM information_schema.tables "
                    "WHERE TABLE_SCHEMA NOT IN ('information_schema', 'mysql', 'performance_schema', 'sys') "
                    "ORDER BY TABLE_SCHEMA, TABLE_NAME"
                )
                rows = cur.fetchall() or []
                return [str(row[0]) for row in rows if row]
        elif dialect == 'dameng':
            cur.execute("SELECT TABLE_NAME FROM USER_TABLES ORDER BY TABLE_NAME")
        else:
            # oracle / oceanbase
            cur.execute("SELECT table_name FROM user_tables ORDER BY table_name")
        rows = cur.fetchall() or []
        return [str(row[0]) for row in rows if row]
    except Exception as exc:
        raise DbError(f'读取表清单失败：{exc}') from exc
    finally:
        try:
            cur.close()
        except Exception:
            pass


def list_columns(conn, dialect: str, table: str) -> list[str]:
    dialect = (dialect or 'oracle').lower()
    table = str(table or '').strip()
    if dialect == 'redis':
        try:
            return [str(conn.type(table) or 'none')]
        except Exception as exc:
            log_failure(logger, 'DB_LIST_COLUMNS_FAILED', exc, level=logging.WARNING)
            logger.warning('DB_LIST_COLUMNS_FAILED dialect=%s', dialect)
            return []
    if dialect == 'mongodb':
        try:
            doc = conn[table].find_one() or {}
            return [str(key) for key in list(doc.keys())[:20]]
        except Exception as exc:
            log_failure(logger, 'DB_LIST_COLUMNS_FAILED', exc, level=logging.WARNING)
            logger.warning('DB_LIST_COLUMNS_FAILED dialect=%s', dialect)
            return []
    cur = _cursor(conn)
    try:
        if dialect == 'mysql':
            if '.' in table:
                schema_name, tbl_name = table.split('.', 1)
                schema_clean = schema_name.replace('`', '').strip()
                tbl_clean = tbl_name.replace('`', '').strip()
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "ORDER BY ORDINAL_POSITION",
                    (schema_clean, tbl_clean),
                )
            else:
                cur.execute(f'SHOW COLUMNS FROM `{table.replace("`", "")}`')
        elif '.' in table and dialect not in ('redis', 'mongodb'):
            owner_name, tbl_name = table.split('.', 1)
            cur.execute(
                "SELECT column_name FROM all_tab_columns WHERE owner = :1 AND table_name = :2 ORDER BY column_id",
                [owner_name.upper(), tbl_name.upper()],
            )
        else:
            # oracle / oceanbase / dameng
            cur.execute(
                "SELECT column_name FROM user_tab_columns WHERE table_name = :1 ORDER BY column_id",
                [table.upper()],
            )
        rows = cur.fetchall() or []
        return [str(row[0]) for row in rows if row]
    except Exception as exc:
        raise DbError(f'读取字段失败：{exc}') from exc
    finally:
        try:
            cur.close()
        except Exception:
            pass


def schema_summary(conn, dialect: str, table_limit: int = 40, col_limit: int = 12) -> str:
    tables = list_tables(conn, dialect)[:table_limit]
    lines = [f'方言：{dialect}', f'表数量（截取前 {len(tables)}）：']
    for table in tables:
        try:
            cols = list_columns(conn, dialect, table)[:col_limit]
        except Exception:
            cols = []
        lines.append(f'- {table}({", ".join(cols)})' if cols else f'- {table}')
    return '\n'.join(lines)


def _wrap_paged(sql: str, dialect: str, offset: int, limit: int) -> str:
    body = strip_sql_comments(sql)
    if body.endswith(';'):
        body = body[:-1].strip()
    verb = leading_verb(body)
    if verb in ('show', 'desc', 'describe', 'explain', 'pragma'):
        return body
    dialect = (dialect or 'oracle').lower()
    if dialect == 'mysql':
        return f'SELECT * FROM ({body}) peng_q LIMIT {int(limit)} OFFSET {int(offset)}'
    # oracle / oceanbase / dameng → ROWNUM
    end = int(offset) + int(limit)
    return (
        'SELECT * FROM ('
        f'SELECT peng_q.*, ROWNUM AS peng_rn FROM ({body}) peng_q WHERE ROWNUM <= {end}'
        f') WHERE peng_rn > {int(offset)}'
    )


def _b(value: Any) -> str:
    """Redis 字节安全解码：二进制 key/value 用 errors='replace' 转文本，不抛 UnicodeDecodeError。"""
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return str(value)


def _redis_list_keys(conn, limit: int = 80) -> list[str]:
    keys = []
    try:
        for key in conn.scan_iter(match='*', count=min(int(limit), 200)):
            keys.append(_b(key))
            if len(keys) >= int(limit):
                break
    except Exception as exc:
        raise DbError(f'Redis SCAN 失败：{exc}') from exc
    return keys


def _parse_redis_command(text: str) -> list[str]:
    import shlex
    raw = strip_sql_comments(text)
    if raw.endswith(';'):
        raw = raw[:-1].strip()
    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = raw.split()
    return [str(item) for item in parts if str(item)]


def _run_redis(conn, sql: str, offset: int, limit: int) -> dict:
    parts = _parse_redis_command(sql)
    if not parts:
        raise DbError('Redis 命令为空')
    cmd = parts[0].lower()
    args = parts[1:]
    rows = []
    columns = ['field', 'value']
    cursor_out = 0
    has_more = False
    if cmd == 'scan':
        cursor = offset if isinstance(offset, (int, dict)) else (0 if not offset else offset)
        match = '*'
        count = int(limit)
        if 'match' in [a.lower() for a in args]:
            for i, token in enumerate(args):
                if str(token).lower() == 'match' and i + 1 < len(args):
                    match = args[i + 1]
                if str(token).lower() == 'count' and i + 1 < len(args):
                    try:
                        count = int(args[i + 1])
                    except ValueError:
                        pass
        from tools.db_redis_ops import redis_scan_page
        page = redis_scan_page(
            conn,
            pattern=match,
            cursor=cursor,
            count=max(count, int(limit)),
            limit=int(limit),
        )
        columns = ['key']
        rows = [[_b(key)] for key in page.get('keys') or []]
        cursor_out = page.get('cursor', 0)
        has_more = not bool(page.get('finished'))
        partial = bool(page.get('partial'))
        failed_nodes = list(page.get('failed_nodes') or [])

        res = {
            'columns': columns,
            'rows': rows,
            'offset': cursor_out,
            'limit': int(limit),
            'has_more': has_more,
            'sql': sql,
            'partial': partial,
            'incomplete': bool(page.get('incomplete')),
            'failed_nodes': failed_nodes,
        }
        if partial or failed_nodes:
            failed_str = ', '.join(failed_nodes)
            res['warning'] = f'Redis 节点扫描不完整，失败节点: {failed_str}'
        return res
    if cmd in ('get', 'type', 'ttl', 'pttl', 'strlen', 'exists'):
        key = args[0] if args else ''
        value = conn.execute_command(*parts)
        rows = [[cmd, _stringify(value)]]
    elif cmd == 'mget':
        values = conn.mget(args) if args else []
        rows = [[key, _stringify(val)] for key, val in zip(args, values)]
    elif cmd == 'hgetall':
        mapping = conn.hgetall(args[0]) if args else {}
        rows = [[_b(k), _stringify(v)] for k, v in mapping.items()]
    elif cmd in ('hkeys', 'hvals'):
        values = conn.execute_command(*parts) or []
        rows = [[_b(item)] for item in values]
        columns = ['value']
    elif cmd == 'lrange':
        values = conn.execute_command(*parts) or []
        rows = [[str(i), _stringify(v)] for i, v in enumerate(values)]
        columns = ['index', 'value']
    elif cmd in ('smembers',):
        values = list(conn.smembers(args[0]) if args else [])
        rows = [[_stringify(v)] for v in values]
        columns = ['value']
    else:
        value = conn.execute_command(*parts)
        if isinstance(value, (list, tuple)):
            rows = [[_stringify(item)] for item in value]
            columns = ['value']
        elif isinstance(value, dict):
            rows = [[_b(k), _stringify(v)] for k, v in value.items()]
        else:
            rows = [[cmd, _stringify(value)]]
    offset_idx = 0 if isinstance(offset, dict) else int(offset or 0)
    sliced = rows[offset_idx: offset_idx + int(limit)]
    return {
        'columns': columns,
        'rows': sliced,
        'offset': offset_idx + len(sliced),
        'limit': int(limit),
        'has_more': offset_idx + len(sliced) < len(rows),
        'sql': sql,
    }


def _parse_mongo_query(text: str) -> tuple[str, dict]:
    import json
    import re
    from tools.ai_harness import strip_markdown_fence
    raw = strip_markdown_fence(strip_sql_comments(text))
    match = re.search(r'db\.([A-Za-z0-9_]+)\.find\((.*)\)', raw, re.DOTALL)
    if match:
        collection = match.group(1)
        body = (match.group(2) or '').strip()
        filt = json.loads(body) if body else {}
        if not isinstance(filt, dict):
            filt = {}
        return collection, filt
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise DbError('MongoDB 查询必须是 JSON 对象')
    collection = str(data.get('collection') or data.get('coll') or '').strip()
    if not collection:
        raise DbError('MongoDB JSON 需要 collection')
    filt = data.get('filter') if isinstance(data.get('filter'), dict) else {}
    return collection, filt


def _run_mongo(conn, sql: str, offset: int, limit: int) -> dict:
    collection, filt = _parse_mongo_query(sql)
    cursor = conn[collection].find(filt).skip(int(offset)).limit(int(limit) + 1)
    docs = list(cursor)
    has_more = len(docs) > int(limit)
    docs = docs[: int(limit)]
    keys = []
    for doc in docs:
        for key in doc.keys():
            if key not in keys:
                keys.append(str(key))
    columns = keys or ['_id']
    rows = []
    for doc in docs:
        rows.append([_stringify(doc.get(col)) for col in columns])
    return {
        'columns': columns,
        'rows': rows,
        'offset': int(offset) + len(rows),
        'limit': int(limit),
        'has_more': has_more,
        'sql': sql,
    }


def _stringify(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, bytes):
        text = value.decode('utf-8', errors='replace')
    else:
        text = str(value)
    if len(text) > CELL_MAX:
        return text[:CELL_MAX] + '…'
    return text


def estimate_cell_bytes(value) -> int:
    """结果单元格近似体积；与 _stringify 实际保留文本一致。"""
    from datetime import date, datetime
    if value is None:
        return 0
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode('utf-8', errors='replace')
    elif isinstance(value, bool):
        text = str(value)
    elif isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, datetime):
        text = value.isoformat(sep=' ', timespec='seconds')
    elif isinstance(value, date):
        text = value.isoformat()
    else:
        text = str(value)
    if len(text) > CELL_MAX:
        text = text[:CELL_MAX] + '…'
    return len(text.encode('utf-8', errors='replace'))


def estimate_row_bytes(row) -> int:
    if not row:
        return 0
    return sum(estimate_cell_bytes(cell) for cell in row)


def run_read_query(conn, dialect: str, sql: str, *, offset: int = 0, limit: int = PAGE_SIZE) -> dict:
    kind = str(dialect or 'oracle').lower()
    reason = reject_reason(sql, kind)
    if reason:
        raise DbError(reason)
    if kind == 'redis':
        redis_offset = offset if isinstance(offset, dict) else int(offset or 0)
        return _run_redis(conn, sql, redis_offset, min(int(limit), MAX_ROWS))
    if kind == 'mongodb':
        return _run_mongo(conn, sql, int(offset), min(int(limit), MAX_ROWS))
    if not is_read_query(sql):
        raise DbError('仅允许查询语句')
    page_limit = max(1, int(limit))
    wrapped = _wrap_paged(sql, dialect, offset, page_limit)
    cur = _cursor(conn)
    try:
        cur.execute(wrapped)
        columns = [str(item[0]) for item in (cur.description or [])]
        rows = cur.fetchall() or []
        drop = [i for i, name in enumerate(columns) if str(name).upper() == 'PENG_RN']
        if drop:
            columns = [name for i, name in enumerate(columns) if i not in drop]
            trimmed = []
            for row in rows:
                trimmed.append(tuple(cell for i, cell in enumerate(row) if i not in drop))
            rows = trimmed
        data = [[_stringify(cell) for cell in row] for row in rows]
        has_more = len(data) >= page_limit
        return {
            'columns': columns,
            'rows': data,
            'offset': int(offset) + len(data),
            'limit': page_limit,
            'has_more': has_more,
            'sql': sql,
        }
    except Exception as exc:
        raise DbError(f'查询失败：{redact_error(str(exc))}') from exc
    finally:
        try:
            cur.close()
        except Exception:
            pass


def fetch_query_chunks(
    conn,
    dialect: str,
    sql: str,
    *,
    offset: int = 0,
    chunk_size: int = FETCH_CHUNK,
    byte_limit: int = RESULT_BYTE_LIMIT,
    cancel=None,
    progress=None,
) -> dict:
    """分块读取查询结果，直到 EOF、取消或字节上限。"""
    import time
    started = time.perf_counter()
    columns: list[str] = []
    rows: list[list] = []
    total_bytes = 0
    cur_offset = int(offset)
    status = 'DONE'
    chunk = max(1, int(chunk_size or FETCH_CHUNK))
    limit = int(byte_limit if byte_limit is not None else RESULT_BYTE_LIMIT)
    try:
        while True:
            if cancel and cancel():
                status = 'CANCELLED'
                break
            page = run_read_query(conn, dialect, sql, offset=cur_offset, limit=chunk)
            if not columns:
                columns = list(page.get('columns') or [])
            batch = list(page.get('rows') or [])
            if not batch:
                status = 'DONE'
                break
            stopped = False
            for row in batch:
                rows.append(row)
                total_bytes += estimate_row_bytes(row)
                if total_bytes >= limit:
                    status = 'LIMIT_REACHED'
                    stopped = True
                    break
            cur_offset = int(page.get('offset') or (cur_offset + len(batch)))
            if progress:
                progress({
                    'rows': int(offset) + len(rows),
                    'bytes': total_bytes,
                    'status': status,
                })
            if stopped:
                break
            if not page.get('has_more'):
                status = 'DONE'
                break
    except Exception as exc:
        status = 'ERROR'
        err = redact_error(str(exc))
        if progress:
            progress({
                'rows': int(offset) + len(rows),
                'bytes': total_bytes,
                'status': status,
            })
        return {
            'columns': columns,
            'rows': rows,
            'offset': cur_offset,
            'has_more': True,
            'sql': sql,
            'status': status,
            'bytes': total_bytes,
            'error': err,
            'elapsed_ms': int((time.perf_counter() - started) * 1000),
            'rowcount': len(rows),
        }
    return {
        'columns': columns,
        'rows': rows,
        'offset': cur_offset,
        'has_more': bool(status == 'LIMIT_REACHED'),
        'sql': sql,
        'status': status,
        'bytes': total_bytes,
        'elapsed_ms': int((time.perf_counter() - started) * 1000),
        'rowcount': len(rows),
    }


def run_console_statement(conn, dialect: str, sql: str, *, offset: int = 0, limit: int = PAGE_SIZE) -> dict:
    """手工控制台执行：读语句分页，写语句确认后由调用方决定才进入这里。"""
    import time
    kind = str(dialect or 'oracle').lower()
    info = classify_statement(sql, kind)
    started = time.perf_counter()
    if info.get('empty'):
        raise DbError('语句为空')
    if info.get('is_read'):
        result = run_read_query(conn, dialect, sql, offset=offset, limit=limit)
        result['elapsed_ms'] = int((time.perf_counter() - started) * 1000)
        result['category'] = info.get('category')
        result['rowcount'] = len(result.get('rows') or [])
        result['tx'] = ''
        return result
    if kind == 'redis':
        redis_offset = offset if isinstance(offset, dict) else int(offset or 0)
        result = _run_redis(conn, sql, redis_offset, min(int(limit), MAX_ROWS))
        result['elapsed_ms'] = int((time.perf_counter() - started) * 1000)
        result['category'] = info.get('category')
        result['rowcount'] = len(result.get('rows') or [])
        result['tx'] = ''
        return result
    if kind == 'mongodb':
        result = _run_mongo_write(conn, sql)
        result['elapsed_ms'] = int((time.perf_counter() - started) * 1000)
        result['category'] = info.get('category')
        return result
    cur = _cursor(conn)
    tx = ''
    try:
        body = strip_sql_comments(sql)
        if body.endswith(';'):
            body = body[:-1].strip()
        cur.execute(body)
        rowcount = cur.rowcount if cur.rowcount is not None else 0
        columns = [str(item[0]) for item in (cur.description or [])]
        rows = []
        if columns:
            fetched = cur.fetchall() or []
            rows = [[_stringify(cell) for cell in row] for row in fetched]
        category = str(info.get('category') or '')
        if category == 'dml':
            try:
                conn.commit()
                tx = 'committed'
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception as rollback_exc:
                    log_failure(logger, 'DB_ROLLBACK_FAILED', rollback_exc, level=logging.WARNING)
                raise DbError(f'提交失败，已尝试回滚：{redact_error(str(exc))}') from exc
        elif category == 'ddl':
            tx = 'implicit'
        elapsed = int((time.perf_counter() - started) * 1000)
        return {
            'columns': columns or ['result'],
            'rows': rows or ([[f'affected {rowcount}']] if not rows else rows),
            'offset': int(offset),
            'limit': int(limit),
            'has_more': False,
            'sql': sql,
            'rowcount': int(rowcount or len(rows)),
            'elapsed_ms': elapsed,
            'category': category,
            'tx': tx,
        }
    except DbError:
        raise
    except Exception as exc:
        if info.get('category') == 'dml':
            try:
                conn.rollback()
            except Exception as rollback_exc:
                log_failure(logger, 'DB_ROLLBACK_FAILED', rollback_exc, level=logging.WARNING)
        raise DbError(f'执行失败：{redact_error(str(exc))}') from exc
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _run_mongo_write(conn, sql: str) -> dict:
    import json
    from tools.ai_harness import strip_markdown_fence
    raw = strip_markdown_fence(strip_sql_comments(sql))
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise DbError('MongoDB 写操作需要 JSON 对象') from exc
    if not isinstance(data, dict):
        raise DbError('MongoDB 写操作需要 JSON 对象')
    collection = str(data.get('collection') or data.get('coll') or '').strip()
    if not collection:
        raise DbError('MongoDB JSON 需要 collection')
    coll = conn[collection]
    result_text = ''
    count = 0
    if data.get('insert') is not None:
        payload = data.get('insert')
        if isinstance(payload, list):
            info = coll.insert_many(payload)
            count = len(list(info.inserted_ids or []))
        else:
            info = coll.insert_one(payload if isinstance(payload, dict) else {'value': payload})
            count = 1
            result_text = str(getattr(info, 'inserted_id', ''))
    elif data.get('delete') is not None or data.get('delete_many') is not None:
        filt = data.get('delete') or data.get('delete_many') or {}
        if not isinstance(filt, dict):
            filt = {}
        info = coll.delete_many(filt)
        count = int(getattr(info, 'deleted_count', 0) or 0)
    elif data.get('update') is not None:
        filt = data.get('filter') if isinstance(data.get('filter'), dict) else {}
        update = data.get('update')
        if not isinstance(update, dict):
            raise DbError('Mongo update 需要文档')
        info = coll.update_many(filt, update)
        count = int(getattr(info, 'modified_count', 0) or 0)
    else:
        raise DbError('无法识别的 Mongo 写操作，请使用 insert/update/delete 字段')
    return {
        'columns': ['result', 'count'],
        'rows': [[result_text or 'ok', str(count)]],
        'offset': 0,
        'limit': PAGE_SIZE,
        'has_more': False,
        'sql': sql,
        'rowcount': count,
        'tx': '',
    }
