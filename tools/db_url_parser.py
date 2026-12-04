# -*- coding: utf-8 -*-
"""数据库连接串 / JDBC URL 解析器（纯 Python，无 Qt / 网络依赖）。

支持：
- OceanBase: jdbc:oceanbase://..., jdbc:oceanbase:oracle://..., jdbc:oceanbase:mysql://..., oceanbase://...
- Oracle: jdbc:oracle:thin:@//host:port/service, jdbc:oracle:thin:@host:port:sid,
          jdbc:oracle:thin:user/pass@..., jdbc:oracle:thin:@(DESCRIPTION=...), oracle://...
- MySQL / MariaDB: jdbc:mysql://..., jdbc:mariadb://..., mysql://..., mysql+pymysql://...
- 达梦 (Dameng): jdbc:dm://..., dm://...
- Redis: redis://..., rediss://...（支持单机与逗号分隔多节点集群）
- MongoDB: mongodb://..., mongodb+srv://...（支持单机、多节点集群与查询参数）
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote

from tools.db_contracts import DEFAULT_PORTS, DIALECTS

_DIALECT_LABELS = dict(DIALECTS)

# 允许用户直接复制配置文件中的键值对行，例如 `spring.datasource.url=jdbc:...` 或 `url: jdbc:...`
_CONFIG_PREFIX_RE = re.compile(
    r'^\s*[A-Za-z0-9_.-]*(?:url|uri|dsn)\s*(?:=\s*|:\s+)',
    re.IGNORECASE,
)

# Oracle TNS 描述符片段匹配
_TNS_HOST_RE = re.compile(r'\(\s*HOST\s*=\s*([^)\s]+)\s*\)', re.IGNORECASE)
_TNS_PORT_RE = re.compile(r'\(\s*PORT\s*=\s*(\d+)\s*\)', re.IGNORECASE)
_TNS_SERVICE_RE = re.compile(r'\(\s*SERVICE_NAME\s*=\s*([^)\s]+)\s*\)', re.IGNORECASE)
_TNS_SID_RE = re.compile(r'\(\s*SID\s*=\s*([^)\s]+)\s*\)', re.IGNORECASE)


class DatabaseUrlParseError(ValueError):
    """数据库连接串无法解析时抛出，消息仅包含安全提示，不含明文凭据。"""


def _strip_outer_quotes(text: str) -> str:
    raw = text.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        return raw[1:-1].strip()
    return raw


def _clean_input(raw_url: str) -> str:
    text = str(raw_url or '').strip()
    if not text:
        raise DatabaseUrlParseError('请输入数据库连接 URL（例如 jdbc:oceanbase://... 或 mysql://...）')
    # 支持多行粘贴时自动定位包含连接协议的那一行
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    picked = lines[0]
    if len(lines) > 1:
        for line in lines:
            lowered = line.lower()
            if any(
                token in lowered
                for token in ('jdbc:', 'oceanbase://', 'oracle://', 'mysql://', 'mariadb://', 'dm://', 'redis://', 'rediss://', 'mongodb://', 'mongodb+srv://')
            ):
                picked = line
                break
    cleaned = _strip_outer_quotes(picked)
    stripped = _CONFIG_PREFIX_RE.sub('', cleaned, count=1).strip()
    if stripped and stripped != cleaned:
        cleaned = _strip_outer_quotes(stripped)
    if not cleaned:
        raise DatabaseUrlParseError('请输入有效的数据库连接 URL')
    return cleaned


def _parse_port(raw_port: str | None, default_port: int) -> int:
    text = str(raw_port or '').strip()
    if not text:
        return int(default_port)
    try:
        value = int(text)
    except ValueError as exc:
        raise DatabaseUrlParseError(f'端口号无效：{text}') from exc
    if not 1 <= value <= 65535:
        raise DatabaseUrlParseError(f'端口号超出范围（1–65535）：{value}')
    return value


def _split_host_port(hostport: str, default_port: int) -> tuple[str, int]:
    token = hostport.strip()
    if not token:
        raise DatabaseUrlParseError('连接串缺少主机地址')
    if token.startswith('['):
        end = token.find(']')
        if end < 0:
            raise DatabaseUrlParseError('IPv6 主机格式无效（缺少闭合括号 ]）')
        host = token[1:end].strip()
        rest = token[end + 1:].strip()
        if rest.startswith(':'):
            port = _parse_port(rest[1:], default_port)
        elif rest:
            raise DatabaseUrlParseError(f'主机端口格式无效：{token}')
        else:
            port = int(default_port)
        if not host:
            raise DatabaseUrlParseError('连接串缺少主机地址')
        return host, port
    if ':' in token:
        host_part, port_part = token.rsplit(':', 1)
        host = host_part.strip()
        if not host:
            raise DatabaseUrlParseError('连接串缺少主机地址')
        return host, _parse_port(port_part, default_port)
    return token, int(default_port)


def _split_authority_path_query(rest: str, *, allow_hash_in_query: bool = True) -> tuple[str, str, dict[str, str]]:
    """手动切分 authority / path / query，避免把 OceanBase 用户名中的 #cluster 误当成 URL fragment。"""
    body = rest
    if not allow_hash_in_query and '#' in body:
        body = body.split('#', 1)[0]
    query_str = ''
    if '?' in body:
        body, query_str = body.split('?', 1)
    if '/' in body:
        authority, path = body.split('/', 1)
    else:
        authority, path = body, ''
    params: dict[str, str] = {}
    if query_str:
        # 兼容部分 JDBC URL 使用 `&` 或 `;` 分隔参数
        normalized_query = query_str.replace(';', '&')
        for key, value in parse_qsl(normalized_query, keep_blank_values=True):
            k = str(key or '').strip().lower()
            if k:
                params[k] = value
    return authority.strip(), unquote(path.strip().lstrip('/')), params


def _extract_userinfo(authority: str) -> tuple[str | None, str | None, str]:
    """从 authority 中提取 (username, password, host_section)；支持 OceanBase user@tenant#cluster:pass@host。"""
    if '@' not in authority:
        return None, None, authority
    # 使用最后一个 @ 分割认证信息与主机列表，避免 user@tenant#cluster 被错误截断
    userinfo, host_section = authority.rsplit('@', 1)
    if ':' in userinfo:
        raw_user, raw_pass = userinfo.split(':', 1)
        return unquote(raw_user), unquote(raw_pass), host_section.strip()
    return unquote(userinfo), None, host_section.strip()


def _parse_query_credentials(params: dict[str, str]) -> tuple[str | None, str | None]:
    user = None
    for key in ('user', 'username', 'uid'):
        if key in params and params[key] != '':
            user = params[key]
            break
    password = None
    for key in ('password', 'passwd', 'pwd'):
        if key in params and params[key] != '':
            password = params[key]
            break
    return user, password


def _parse_host_list(host_section: str, default_port: int) -> list[dict]:
    raw_nodes = [part.strip() for part in host_section.split(',') if part.strip()]
    if not raw_nodes:
        raise DatabaseUrlParseError('连接串缺少主机地址')
    nodes = []
    for node in raw_nodes:
        host, port = _split_host_port(node, default_port)
        nodes.append({'host': host, 'port': port})
    return nodes


def _parse_oracle_jdbc(rest: str) -> dict:
    """解析 jdbc:oracle:thin:... 与 jdbc:oracle:oci:...。"""
    body = rest.strip()
    # 剥离 thin: / oci: / oci8: / kprb: 驱动子协议
    sub_match = re.match(r'^(?:thin|oci8?|kprb)\s*:', body, re.IGNORECASE)
    if sub_match:
        body = body[sub_match.end():].strip()

    if '@' not in body:
        raise DatabaseUrlParseError('Oracle JDBC URL 缺少 @ 主机段（示例：jdbc:oracle:thin:@//host:1521/ORCL）')

    cred_part, target_part = body.rsplit('@', 1)
    username = None
    password = None
    cred_part = cred_part.strip()
    if cred_part:
        if '/' in cred_part:
            raw_user, raw_pass = cred_part.split('/', 1)
            username = unquote(raw_user.strip())
            password = unquote(raw_pass)
        else:
            username = unquote(cred_part)

    target = target_part.strip()
    notes: list[str] = []

    # 形态 1：TNS DESCRIPTOR，例如 @(DESCRIPTION=(ADDRESS=(HOST=10.0.0.1)(PORT=1521))(CONNECT_DATA=(SERVICE_NAME=ORCL)))
    if target.startswith('(') or 'DESCRIPTION' in target.upper():
        hosts = _TNS_HOST_RE.findall(target)
        ports = _TNS_PORT_RE.findall(target)
        services = _TNS_SERVICE_RE.findall(target)
        sids = _TNS_SID_RE.findall(target)
        if not hosts:
            raise DatabaseUrlParseError('无法从 Oracle TNS 描述符中提取 HOST')
        host = hosts[0].strip()
        port = _parse_port(ports[0] if ports else None, DEFAULT_PORTS['oracle'])
        database = (services[0] if services else (sids[0] if sids else '')).strip()
        if len(hosts) > 1:
            notes.append(f'检测到 {len(hosts)} 个 TNS 地址，已采用首个主机 {host}:{port}')
        return {
            'dialect': 'oracle',
            'host': host,
            'port': port,
            'database': database,
            'username': username,
            'password': password,
            'mode': 'standalone',
            'notes': notes,
        }

    # 剥离查询参数
    query_params: dict[str, str] = {}
    if '?' in target:
        target, qstr = target.split('?', 1)
        for key, value in parse_qsl(qstr.replace(';', '&'), keep_blank_values=True):
            k = str(key or '').strip().lower()
            if k:
                query_params[k] = value

    if target.startswith('//'):
        # Easy Connect: @//host:1521/service_name
        authority, path, _ = _split_authority_path_query(target[2:], allow_hash_in_query=True)
        nodes = _parse_host_list(authority, DEFAULT_PORTS['oracle'])
        host = nodes[0]['host']
        port = nodes[0]['port']
        if len(nodes) > 1:
            notes.append(f'检测到 {len(nodes)} 个主机，已采用首个主机 {host}:{port}')
        database = path.split('/', 1)[0].strip()
    else:
        # 传统写法：@host:1521:SID 或 @host:1521/service_name 或 @host/service
        if '/' in target:
            host_part, db_part = target.split('/', 1)
            host, port = _split_host_port(host_part, DEFAULT_PORTS['oracle'])
            database = unquote(db_part.split('/', 1)[0].strip())
        else:
            parts = target.rsplit(':', 2)
            if len(parts) == 3:
                host, port = _split_host_port(f'{parts[0]}:{parts[1]}', DEFAULT_PORTS['oracle'])
                database = unquote(parts[2].strip())
            elif len(parts) == 2:
                host, port = _split_host_port(target, DEFAULT_PORTS['oracle'])
                database = ''
            else:
                host = target.strip()
                if not host:
                    raise DatabaseUrlParseError('Oracle 连接串缺少主机地址')
                port = DEFAULT_PORTS['oracle']
                database = ''

    q_user, q_pass = _parse_query_credentials(query_params)
    if username is None and q_user is not None:
        username = q_user
    if password is None and q_pass is not None:
        password = q_pass

    return {
        'dialect': 'oracle',
        'host': host,
        'port': port,
        'database': database,
        'username': username,
        'password': password,
        'mode': 'standalone',
        'notes': notes,
    }


def _parse_sql_url(dialect: str, rest: str, *, explicit_mode: str | None = None) -> dict:
    default_port = DEFAULT_PORTS[dialect]
    authority, path, params = _split_authority_path_query(rest, allow_hash_in_query=True)
    username, password, host_section = _extract_userinfo(authority)
    nodes = _parse_host_list(host_section, default_port)
    host = nodes[0]['host']
    port = nodes[0]['port']

    notes: list[str] = []
    if len(nodes) > 1:
        notes.append(f'检测到 {len(nodes)} 个主机，已采用首个主机 {host}:{port}')

    database = path.split('/', 1)[0].strip() if path else ''
    if not database:
        for key in ('schema', 'currentschema', 'database', 'dbname'):
            if params.get(key):
                database = params[key].strip()
                break

    q_user, q_pass = _parse_query_credentials(params)
    if username is None and q_user is not None:
        username = q_user
    if password is None and q_pass is not None:
        password = q_pass

    mode = 'standalone'
    if dialect == 'oceanbase':
        mode_hint = (
            explicit_mode
            or params.get('compatiblemode')
            or params.get('compatibilitymode')
            or params.get('mode')
            or ''
        ).strip().lower()
        mode = 'mysql' if mode_hint == 'mysql' else 'oracle'

    ssl_param = (params.get('usessl') or params.get('sslmode') or '').strip().lower()
    if ssl_param in ('true', '1', 'require', 'required', 'verify_ca', 'verify_identity'):
        notes.append('连接串含 SSL/TLS 参数，可在「高级选项 → SSH / TLS」中补充证书')

    return {
        'dialect': dialect,
        'host': host,
        'port': port,
        'database': database,
        'username': username,
        'password': password,
        'mode': mode,
        'notes': notes,
    }


def _parse_redis_url(rest: str, *, tls: bool = False) -> dict:
    authority, path, params = _split_authority_path_query(rest, allow_hash_in_query=False)
    username, password, host_section = _extract_userinfo(authority)
    nodes = _parse_host_list(host_section, DEFAULT_PORTS['redis'])

    q_user, q_pass = _parse_query_credentials(params)
    if username is None and q_user is not None:
        username = q_user
    if password is None and q_pass is not None:
        password = q_pass

    db_index = path.split('/', 1)[0].strip() if path else ''
    if not db_index and params.get('db'):
        db_index = params['db'].strip()
    if db_index and not db_index.isdigit():
        raise DatabaseUrlParseError(f'Redis DB 序号无效：{db_index}（应为非负整数）')

    clean_user = (username or '').strip()
    clean_pass = password if password is not None else ''
    if clean_user:
        auth_mode = 'acl'
    elif clean_pass:
        auth_mode = 'password'
    else:
        auth_mode = 'none'

    is_cluster = len(nodes) > 1 or params.get('cluster', '').strip().lower() in ('1', 'true')
    notes: list[str] = []
    if tls:
        notes.append('检测到 rediss:// 协议，如需 TLS 可在「高级选项 → SSH / TLS」中启用')

    return {
        'dialect': 'redis',
        'host': nodes[0]['host'],
        'port': nodes[0]['port'],
        'database': '' if is_cluster else (db_index or '0'),
        'username': clean_user if auth_mode == 'acl' else '',
        'password': clean_pass if auth_mode != 'none' else None,
        'mode': 'cluster' if is_cluster else 'standalone',
        'auth_mode': auth_mode,
        'seed_nodes': nodes,
        'notes': notes,
    }


def _parse_mongodb_url(cleaned: str, rest: str, *, is_srv: bool = False) -> dict:
    authority, path, params = _split_authority_path_query(rest, allow_hash_in_query=False)
    username, password, host_section = _extract_userinfo(authority)
    database = path.split('/', 1)[0].strip() if path else ''
    auth_source = (params.get('authsource') or '').strip()
    auth_mechanism = (params.get('authmechanism') or '').strip()
    replica_set = (params.get('replicaset') or '').strip()

    notes: list[str] = []
    if is_srv:
        if not host_section:
            raise DatabaseUrlParseError('MongoDB SRV 连接串缺少主机地址')
        notes.append('mongodb+srv:// 连接串将保留在「连接串 / 主机」字段中直接使用')
        return {
            'dialect': 'mongodb',
            'host': cleaned,
            'port': DEFAULT_PORTS['mongodb'],
            'database': database,
            'username': username,
            'password': password,
            'mode': 'standalone',
            'auth_source': auth_source,
            'auth_mechanism': auth_mechanism,
            'replica_set_name': replica_set,
            'notes': notes,
            'keep_full_uri': True,
        }

    nodes = _parse_host_list(host_section, DEFAULT_PORTS['mongodb'])
    is_cluster = len(nodes) > 1 or bool(replica_set)
    tls_param = (params.get('tls') or params.get('ssl') or '').strip().lower()
    if tls_param in ('true', '1'):
        notes.append('检测到 TLS/SSL 参数，可在「高级选项 → SSH / TLS」中启用')

    return {
        'dialect': 'mongodb',
        'host': nodes[0]['host'],
        'port': nodes[0]['port'],
        'database': database,
        'username': username,
        'password': password,
        'mode': 'cluster' if is_cluster else 'standalone',
        'seed_nodes': nodes,
        'auth_source': auth_source,
        'auth_mechanism': auth_mechanism,
        'replica_set_name': replica_set,
        'notes': notes,
        'keep_full_uri': False,
    }


def parse_database_url(raw_url: str) -> dict:
    """将常见 JDBC / 数据库 URI 解析为 ConnectionDialog 可直接填充的字典。

    返回字段：
      - dialect: oracle / mysql / oceanbase / dameng / redis / mongodb
      - host: str
      - port: int
      - database: str
      - username: str | None（仅在连接串包含用户名时非 None）
      - password: str | None（仅在连接串包含密码时非 None）
      - mode: oracle / mysql / standalone / cluster
      - 可选字段：auth_mode, seed_nodes, auth_source, auth_mechanism, replica_set_name, keep_full_uri
      - suggested_name: str（不含凭据的安全默认连接名建议）
      - summary: str（不含明文密码的安全解析摘要）
      - notes: list[str]
    """
    cleaned = _clean_input(raw_url)
    lowered = cleaned.lower()

    if lowered.startswith('jdbc:oceanbase:oracle://'):
        result = _parse_sql_url('oceanbase', cleaned[len('jdbc:oceanbase:oracle://'):], explicit_mode='oracle')
    elif lowered.startswith('jdbc:oceanbase:mysql://'):
        result = _parse_sql_url('oceanbase', cleaned[len('jdbc:oceanbase:mysql://'):], explicit_mode='mysql')
    elif lowered.startswith('jdbc:oceanbase://'):
        result = _parse_sql_url('oceanbase', cleaned[len('jdbc:oceanbase://'):])
    elif lowered.startswith('oceanbase://'):
        result = _parse_sql_url('oceanbase', cleaned[len('oceanbase://'):])
    elif lowered.startswith('jdbc:oracle:'):
        result = _parse_oracle_jdbc(cleaned[len('jdbc:oracle:'):])
    elif lowered.startswith('oracle://'):
        result = _parse_sql_url('oracle', cleaned[len('oracle://'):])
    elif lowered.startswith('jdbc:mysql://'):
        result = _parse_sql_url('mysql', cleaned[len('jdbc:mysql://'):])
    elif lowered.startswith('jdbc:mariadb://'):
        result = _parse_sql_url('mysql', cleaned[len('jdbc:mariadb://'):])
    elif lowered.startswith('mysql+pymysql://'):
        result = _parse_sql_url('mysql', cleaned[len('mysql+pymysql://'):])
    elif lowered.startswith('mysql://'):
        result = _parse_sql_url('mysql', cleaned[len('mysql://'):])
    elif lowered.startswith('mariadb://'):
        result = _parse_sql_url('mysql', cleaned[len('mariadb://'):])
    elif lowered.startswith('jdbc:dm://'):
        result = _parse_sql_url('dameng', cleaned[len('jdbc:dm://'):])
    elif lowered.startswith('dm://'):
        result = _parse_sql_url('dameng', cleaned[len('dm://'):])
    elif lowered.startswith('rediss://'):
        result = _parse_redis_url(cleaned[len('rediss://'):], tls=True)
    elif lowered.startswith('redis://'):
        result = _parse_redis_url(cleaned[len('redis://'):], tls=False)
    elif lowered.startswith('mongodb+srv://'):
        result = _parse_mongodb_url(cleaned, cleaned[len('mongodb+srv://'):], is_srv=True)
    elif lowered.startswith('mongodb://'):
        result = _parse_mongodb_url(cleaned, cleaned[len('mongodb://'):], is_srv=False)
    elif lowered.startswith(('jdbc:postgresql:', 'postgres://', 'postgresql://')):
        raise DatabaseUrlParseError('当前数据中心暂未内置 PostgreSQL 引擎，支持 OceanBase / Oracle / MySQL / 达梦 / Redis / MongoDB')
    else:
        raise DatabaseUrlParseError(
            '未识别的连接串格式。支持 jdbc:oceanbase://、jdbc:oracle:thin:@...、jdbc:mysql://、jdbc:dm://、redis://、mongodb://'
        )

    dialect = result['dialect']
    label = _DIALECT_LABELS.get(dialect, dialect.upper())
    mode = result.get('mode') or ''
    if dialect == 'oceanbase':
        display_kind = f"{label}（{'MySQL' if mode == 'mysql' else 'Oracle'} 模式）"
    elif dialect in ('redis', 'mongodb') and mode == 'cluster':
        display_kind = f'{label}（集群）'
    else:
        display_kind = label

    target_host = result.get('host') or ''
    if result.get('keep_full_uri'):
        # 避免建议名中出现凭据
        suggested_host = 'MongoDB SRV'
        endpoint = result.get('database') or 'SRV'
    else:
        suggested_host = target_host
        endpoint = f"{target_host}:{result.get('port')}"
        if result.get('database'):
            endpoint = f"{endpoint} / {result['database']}"

    if result.get('database') and suggested_host:
        suggested_name = f"{label}-{result['database']}"
    elif suggested_host:
        suggested_name = f"{label}-{suggested_host}"
    else:
        suggested_name = label

    cred_parts = []
    if result.get('username'):
        cred_parts.append('用户名')
    if result.get('password') not in (None, ''):
        cred_parts.append('密码')
    cred_suffix = f"（已填充{'与'.join(cred_parts)}）" if cred_parts else ''

    result['suggested_name'] = suggested_name
    result['summary'] = f"已识别 {display_kind} · {endpoint}{cred_suffix}"
    return result
