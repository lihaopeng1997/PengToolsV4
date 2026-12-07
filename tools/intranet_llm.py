# -*- coding: utf-8 -*-
"""内网 OpenAI 兼容客户端：多配置；仅 loopback / RFC1918 / link-local。

默认关闭。每次请求解析主机全部 IP，拒绝公网与 DNS rebinding。
请求绕过 HTTP_PROXY。Token 仅 DPAPI/enc 存储。
"""

from __future__ import annotations

from contextlib import contextmanager
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from itertools import chain
from urllib.parse import urljoin, urlparse

from config import AI_LOCAL_FILE, ensure_config_dir
from tools import anthropic_compat
from tools.agent_core.contracts import CancellationToken
from tools.agent_core.streaming import ModelStreamParser, SSEModelError, StreamingError
from tools.llm_transport import (
    AGENT_MAX_TOKENS_CEILING,
    CHAT_DEFAULT_MAX_TOKENS,
    ThinkTagStreamFilter,
    extract_response_socket,
    force_close_http_response,
    normalize_max_tokens,
)
from tools.llm_health import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    classify_llm_error,
    record_model_failure,
    record_model_ok,
)
from tools.security_redaction import is_sensitive_name

INTRANET_DEFAULT_NAME = 'qianwen3.8'
INTRANET_DEFAULT_BASE_URL = 'http://10.128.25.142:18002/v1'
INTRANET_DEFAULT_MODEL = 'qwen3.8'

DEFAULT_AI_LOCAL = {
    'provider': 'intranet',
    # 'openai' = /v1/chat/completions；'anthropic' = /v1/messages（Claude Code 网关）
    'api_protocol': 'openai',
    'enabled': True,
    'base_url': INTRANET_DEFAULT_BASE_URL,
    'model': INTRANET_DEFAULT_MODEL,
    'timeout_seconds': 120,
    'ssl_verify': True,
    'token': '',
    'app_tag': '',
    'max_tokens': 8192,
    # Optional model context window in tokens (0 = auto-infer by model name, default 128K).
    'context_window_tokens': 0,
    'project_id': 'prpcar',
    'supports_vision': False,
    # Data-center Agent declarations are opt-in.  These fields are metadata
    # for the Agent host; the legacy chat_completions path ignores them.
    'agent_capability': 'unknown',
    'agent_reasoning_fields': [],
    'agent_deadline_seconds': 60.0,
    'agent_max_turn_seconds': 600.0,
    'agent_max_reasoning_bytes': 64 * 1024,
    'agent_max_text_bytes': 128 * 1024,
    'agent_max_tool_argument_bytes': 32 * 1024,
    'agent_max_raw_buffer_bytes': 2 * 1024 * 1024,
}

AGENT_CAPABILITIES = ('unknown', 'native_tools', 'strict_json', 'text_only')
DEFAULT_AGENT_CAPABILITY = 'unknown'
DEFAULT_AGENT_REASONING_FIELDS = ()
DEFAULT_AGENT_DEADLINE_SECONDS = 60.0
DEFAULT_AGENT_MAX_REASONING_BYTES = 64 * 1024
DEFAULT_AGENT_MAX_TEXT_BYTES = 128 * 1024
DEFAULT_AGENT_MAX_TOOL_ARGUMENT_BYTES = 32 * 1024
DEFAULT_AGENT_MAX_RAW_BUFFER_BYTES = 2 * 1024 * 1024

_AGENT_CAPABILITY_ALIASES = {
    'native': 'native_tools',
    'tools': 'native_tools',
    'function_calling': 'native_tools',
    'function-calling': 'native_tools',
    'json': 'strict_json',
    'strict': 'strict_json',
    'text': 'text_only',
    'draft': 'text_only',
}

_AGENT_DEADLINE_ALIASES = ('agent_deadline_seconds', 'deadline_seconds', 'model_timeout_seconds')
_AGENT_REASONING_ALIASES = ('agent_reasoning_fields', 'reasoning_fields')
_AGENT_REASONING_MAX_ALIASES = (
    'agent_max_reasoning_bytes', 'max_reasoning_bytes',
    'reasoning_max_bytes', 'max_reasoning_buffer_bytes',
)
_AGENT_TEXT_MAX_ALIASES = (
    'agent_max_text_bytes', 'max_text_bytes',
    'text_max_bytes', 'max_text_buffer_bytes',
)
_AGENT_TOOL_MAX_ALIASES = (
    'agent_max_tool_argument_bytes', 'max_tool_argument_bytes',
    'tool_argument_max_bytes', 'max_tool_args_bytes',
)
_AGENT_RAW_MAX_ALIASES = (
    'agent_max_raw_buffer_bytes', 'max_raw_buffer_bytes',
    'raw_buffer_max_bytes', 'max_raw_bytes',
)

CATALOG_VERSION = 2
MODEL_PROVIDERS = ('intranet', 'deepseek')
DEEPSEEK_BASE_URL = 'https://api.deepseek.com'
DEEPSEEK_DEFAULT_MODEL = 'deepseek-flash'

# 粘贴完整 Chat Completions URL 时剥掉的后缀
_CHAT_SUFFIXES = (
    '/chat/completions',
    '/completions',
    '/models',
)

PUBLIC_MODEL_HOSTS = frozenset({
    'api.openai.com', 'openai.com',
    'api.deepseek.com', 'deepseek.com',
    'api.anthropic.com', 'anthropic.com',
    'generativelanguage.googleapis.com',
    'api.groq.com', 'groq.com',
    'api.together.xyz',
    'openrouter.ai',
})

_PUBLIC_HINTS = ('openai', 'deepseek', 'anthropic', 'googleapis', 'openrouter', 'groq')


class IntranetLlmError(Exception):
    """配置或请求失败（给界面原文）。"""


class ChatRequestCancelled(IntranetLlmError):
    """The host stopped this chat request."""


class _IntranetHttpError(IntranetLlmError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(f'HTTP {status_code}：{detail}')
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def _new_id() -> str:
    return uuid.uuid4().hex


def normalize_agent_capability(value) -> str:
    """Keep the persisted Agent request mode explicit and closed."""
    text = str(value or '').strip().lower()
    if text in AGENT_CAPABILITIES:
        return text
    return _AGENT_CAPABILITY_ALIASES.get(text, DEFAULT_AGENT_CAPABILITY)


def normalize_agent_reasoning_fields(value) -> list[str]:
    """Return only explicitly named, non-empty reasoning fields.

    A scalar string is accepted as a one-field legacy form; comma-separated
    strings are treated as a small compatibility list.  Arbitrary objects,
    wildcards and malformed names are ignored instead of becoming a request
    hint.  Dotted names are allowed because the Agent stream parser supports
    explicit nested mappings.
    """
    if isinstance(value, str):
        values = value.split(',')
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        return []
    fields = []
    for item in values:
        if not isinstance(item, str):
            continue
        field_name = item.strip()
        if not field_name or len(field_name) > 128:
            continue
        if not all(char.isalnum() or char in '._-' for char in field_name):
            continue
        if field_name not in fields:
            fields.append(field_name)
    return fields


def _first_config_value(raw: dict, keys: tuple[str, ...], default):
    for key in keys:
        if key in raw:
            return raw.get(key)
    return default


def _normalize_agent_float(value, *, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    if not math.isfinite(parsed):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _normalize_agent_int(value, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def normalize_ai_local(raw) -> dict:
    result = dict(DEFAULT_AI_LOCAL)
    result['agent_reasoning_fields'] = list(DEFAULT_AGENT_REASONING_FIELDS)
    if isinstance(raw, dict):
        provider = raw.get('provider', 'intranet')
        # Preserve an explicit unknown provider so it cannot silently become
        # the private-network route.  The call boundary validates it before
        # opening a socket or decrypting a token.
        result['provider'] = provider.strip().lower() if isinstance(provider, str) else provider
        result['enabled'] = bool(raw.get('enabled', False))
        result['api_protocol'] = anthropic_compat.protocol_for_config(raw)
        result['base_url'] = str(raw.get('base_url') or '').strip()
        result['model'] = str(raw.get('model') or '').strip()
        if result['provider'] == 'deepseek':
            # DeepSeek never inherits the permissive intranet bool coercion;
            # preserve invalid values for a visible settings error.
            result['ssl_verify'] = raw.get('ssl_verify', True)
        else:
            result['ssl_verify'] = bool(raw.get('ssl_verify', True))
        result['token'] = str(raw.get('token') or '')
        result['app_tag'] = str(raw.get('app_tag') or '').strip()
        result['project_id'] = str(raw.get('project_id') or 'prpcar').strip() or 'prpcar'
        result['supports_vision'] = bool(raw.get('supports_vision', False))
        capability = _first_config_value(
            raw,
            ('agent_capability', 'capability', 'agent_mode'),
            DEFAULT_AGENT_CAPABILITY,
        )
        result['agent_capability'] = normalize_agent_capability(capability)
        reasoning_fields = _first_config_value(
            raw,
            _AGENT_REASONING_ALIASES,
            DEFAULT_AGENT_REASONING_FIELDS,
        )
        result['agent_reasoning_fields'] = normalize_agent_reasoning_fields(reasoning_fields)
        result['agent_deadline_seconds'] = _normalize_agent_float(
            _first_config_value(raw, _AGENT_DEADLINE_ALIASES, DEFAULT_AGENT_DEADLINE_SECONDS),
            default=DEFAULT_AGENT_DEADLINE_SECONDS,
            minimum=0.01,
            maximum=600.0,
        )
        result['agent_max_turn_seconds'] = _normalize_agent_float(
            raw.get('agent_max_turn_seconds', 600.0), default=600.0, minimum=1.0, maximum=3600.0,
        )
        result['agent_max_reasoning_bytes'] = _normalize_agent_int(
            _first_config_value(raw, _AGENT_REASONING_MAX_ALIASES, DEFAULT_AGENT_MAX_REASONING_BYTES),
            default=DEFAULT_AGENT_MAX_REASONING_BYTES,
            minimum=1,
            maximum=4 * 1024 * 1024,
        )
        result['agent_max_text_bytes'] = _normalize_agent_int(
            _first_config_value(raw, _AGENT_TEXT_MAX_ALIASES, DEFAULT_AGENT_MAX_TEXT_BYTES),
            default=DEFAULT_AGENT_MAX_TEXT_BYTES,
            minimum=1,
            maximum=4 * 1024 * 1024,
        )
        result['agent_max_tool_argument_bytes'] = _normalize_agent_int(
            _first_config_value(raw, _AGENT_TOOL_MAX_ALIASES, DEFAULT_AGENT_MAX_TOOL_ARGUMENT_BYTES),
            default=DEFAULT_AGENT_MAX_TOOL_ARGUMENT_BYTES,
            minimum=1,
            maximum=4 * 1024 * 1024,
        )
        result['agent_max_raw_buffer_bytes'] = _normalize_agent_int(
            _first_config_value(raw, _AGENT_RAW_MAX_ALIASES, DEFAULT_AGENT_MAX_RAW_BUFFER_BYTES),
            default=DEFAULT_AGENT_MAX_RAW_BUFFER_BYTES,
            minimum=1,
            maximum=8 * 1024 * 1024,
        )
        result['max_tokens'] = normalize_max_tokens(
            raw.get('max_tokens'),
            default=CHAT_DEFAULT_MAX_TOKENS,
            ceiling=AGENT_MAX_TOKENS_CEILING,
        )
        if raw.get('agent_max_tokens') not in (None, '', 0):
            result['agent_max_tokens'] = normalize_max_tokens(
                raw.get('agent_max_tokens'),
                default=CHAT_DEFAULT_MAX_TOKENS,
                ceiling=AGENT_MAX_TOKENS_CEILING,
            )
        from tools.agent_core.token_estimator import normalize_context_window_tokens
        result['context_window_tokens'] = normalize_context_window_tokens(
            raw.get('context_window_tokens', raw.get('max_context_tokens', 0))
        )
        try:
            result['timeout_seconds'] = max(5, min(300, int(raw.get('timeout_seconds') or 120)))
        except (TypeError, ValueError):
            result['timeout_seconds'] = 120
        if raw.get('id'):
            result['id'] = str(raw.get('id'))
        if raw.get('name'):
            result['name'] = str(raw.get('name') or '').strip()
        if raw.get('created_at'):
            result['created_at'] = str(raw.get('created_at'))
        if raw.get('updated_at'):
            result['updated_at'] = str(raw.get('updated_at'))
        models = raw.get('available_models')
        if isinstance(models, list):
            result['available_models'] = [str(item) for item in models if str(item).strip()]
    return result


def normalize_model_item(raw) -> dict:
    return _normalize_item(raw)


def normalize_provider(value) -> str:
    if not isinstance(value, str):
        raise IntranetLlmError('Model provider is invalid; choose Intranet or DeepSeek.')
    provider = value.strip().lower()
    if provider not in MODEL_PROVIDERS:
        raise IntranetLlmError('Unsupported model provider; choose Intranet or DeepSeek.')
    return provider


def provider_for_config(cfg) -> str:
    if not isinstance(cfg, dict):
        raise IntranetLlmError('Model configuration is invalid.')
    # Only a missing field on a legacy profile receives the intranet default.
    value = cfg['provider'] if 'provider' in cfg else 'intranet'
    return normalize_provider(value)


def validate_profile_config(cfg, *, require_base_url: bool = False) -> str:
    """Validate provider-specific routing before credentials or network use."""

    provider = provider_for_config(cfg)
    if provider == 'deepseek':
        verify = cfg['ssl_verify'] if 'ssl_verify' in cfg else True
        if type(verify) is not bool or verify is not True:
            raise IntranetLlmError('DeepSeek requires TLS certificate verification to be enabled.')
        base_url = str(cfg.get('base_url') or '').strip()
        if require_base_url or base_url:
            validate_profile_base_url(base_url, provider)
    elif require_base_url and not str(cfg.get('base_url') or '').strip():
        raise IntranetLlmError('Enter the model Base URL.')
    return provider


def validate_profile_base_url(url: str, provider='intranet') -> str:
    provider = normalize_provider(provider)
    if provider == 'intranet':
        return validate_base_url(url)
    text = str(url or '').strip()
    if not text:
        raise IntranetLlmError('Enter the DeepSeek Base URL.')
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError as exc:
        raise IntranetLlmError('DeepSeek Base URL must use https://api.deepseek.com.') from exc
    path = parsed.path or ''
    if (
        parsed.scheme.lower() != 'https'
        or (parsed.hostname or '').lower() != 'api.deepseek.com'
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or path not in ('', '/', '/v1', '/v1/')
        or parsed.params
        or parsed.query
        or parsed.fragment
        or '?' in text
        or '#' in text
    ):
        raise IntranetLlmError(
            'DeepSeek only allows https://api.deepseek.com or https://api.deepseek.com/v1.'
        )
    return text.rstrip('/')


def _normalize_item(raw) -> dict:
    item = normalize_ai_local(raw if isinstance(raw, dict) else {})
    item['id'] = str((raw or {}).get('id') or item.get('id') or _new_id())
    item['name'] = str((raw or {}).get('name') or item.get('name') or '默认配置').strip() or '默认配置'
    item['created_at'] = str((raw or {}).get('created_at') or item.get('created_at') or _now())
    item['updated_at'] = str((raw or {}).get('updated_at') or item.get('updated_at') or item['created_at'])
    item['available_models'] = list(item.get('available_models') or [])
    return item


def _empty_catalog() -> dict:
    return {'version': CATALOG_VERSION, 'active_model_id': '', 'items': []}


def _is_catalog(raw) -> bool:
    return isinstance(raw, dict) and isinstance(raw.get('items'), list)


def normalize_catalog(raw) -> dict:
    if _is_catalog(raw):
        items = [_normalize_item(item) for item in raw.get('items') or [] if isinstance(item, dict)]
        names = {}
        for item in items:
            base = item['name']
            if base in names:
                names[base] += 1
                item['name'] = f'{base} ({names[base]})'
            else:
                names[base] = 1
        active = str(raw.get('active_model_id') or '')
        ids = {item['id'] for item in items}
        if active not in ids:
            enabled = next((item['id'] for item in items if item.get('enabled')), '')
            active = enabled or (items[0]['id'] if items else '')
        return {'version': CATALOG_VERSION, 'active_model_id': active, 'items': items}
    if isinstance(raw, dict) and (raw.get('base_url') or raw.get('model') or 'enabled' in raw or raw.get('token')):
        item = _normalize_item(raw)
        if not str(raw.get('name') or '').strip():
            item['name'] = '默认配置'
        return {'version': CATALOG_VERSION, 'active_model_id': item['id'], 'items': [item]}
    return _empty_catalog()


def _atomic_write_json(path: str, payload: dict) -> None:
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.ai-local-', suffix='.tmp', dir=directory, text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _read_raw():
    ensure_config_dir()
    try:
        with open(AI_LOCAL_FILE, 'r', encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError, TypeError):
        return None


def load_model_catalog() -> dict:
    raw = _read_raw()
    if raw is None:
        return _empty_catalog()
    catalog = normalize_catalog(raw)
    if not _is_catalog(raw) and os.environ.get('QT_QPA_PLATFORM') != 'offscreen':
        try:
            _atomic_write_json(AI_LOCAL_FILE, catalog)
        except OSError:
            pass
    return catalog


def save_model_catalog(catalog) -> dict:
    ensure_config_dir()
    normalized = normalize_catalog(catalog)
    _atomic_write_json(AI_LOCAL_FILE, normalized)
    return normalized


def get_item_by_id(model_id: str, catalog=None) -> dict | None:
    data = catalog if isinstance(catalog, dict) else load_model_catalog()
    wanted = str(model_id or '')
    for item in data.get('items') or []:
        if item.get('id') == wanted:
            return dict(item)
    return None


def get_active_item(catalog=None) -> dict:
    data = catalog if isinstance(catalog, dict) else load_model_catalog()
    item = get_item_by_id(data.get('active_model_id'), data)
    if item:
        return item
    items = list(data.get('items') or [])
    if items:
        return dict(items[0])
    profile = normalize_ai_local({})
    profile['name'] = INTRANET_DEFAULT_NAME
    profile['available_models'] = [INTRANET_DEFAULT_MODEL]
    return profile


def list_enabled_items(catalog=None) -> list[dict]:
    data = catalog if isinstance(catalog, dict) else load_model_catalog()
    result = []
    for item in data.get('items') or []:
        if item.get('enabled') and str(item.get('base_url') or '').strip():
            result.append(dict(item))
    return result


def upsert_model_item(
    item: dict,
    *,
    make_active: bool = False,
    token_action: str = 'preserve',
) -> dict:
    if token_action not in ('preserve', 'replace', 'clear'):
        raise IntranetLlmError('Token update action must be preserve, replace, or clear.')
    catalog = load_model_catalog()
    data = _normalize_item(item)
    provider = provider_for_config(data)
    data['provider'] = provider
    validate_profile_config(data, require_base_url=bool(data.get('enabled')))
    if provider == 'deepseek':
        data['app_tag'] = ''
    data['updated_at'] = _now()
    names = {
        str(row.get('name') or '')
        for row in catalog.get('items') or []
        if row.get('id') != data['id']
    }
    if data['name'] in names:
        raise IntranetLlmError('配置名称不可重复')
    found = False
    rows = list(catalog.get('items') or [])
    for index, row in enumerate(rows):
        if row.get('id') == data['id']:
            try:
                previous_provider = provider_for_config(row)
            except IntranetLlmError:
                previous_provider = None
            if token_action == 'replace':
                data['token'] = str(data.get('token') or '')
            elif token_action == 'clear':
                data['token'] = ''
            else:
                data['token'] = (
                    str(row.get('token') or '')
                    if previous_provider == provider
                    else ''
                )
            if not data.get('created_at'):
                data['created_at'] = row.get('created_at') or _now()
            rows[index] = data
            found = True
            break
    if not found:
        if token_action != 'replace':
            data['token'] = ''
        data['created_at'] = data.get('created_at') or _now()
        rows.append(data)
    catalog['items'] = rows
    if make_active or not catalog.get('active_model_id'):
        catalog['active_model_id'] = data['id']
    save_model_catalog(catalog)
    return data


def delete_model_item(model_id: str) -> dict:
    catalog = load_model_catalog()
    wanted = str(model_id or '')
    rows = [row for row in catalog.get('items') or [] if row.get('id') != wanted]
    catalog['items'] = rows
    if catalog.get('active_model_id') == wanted:
        enabled = next((row['id'] for row in rows if row.get('enabled')), '')
        catalog['active_model_id'] = enabled or (rows[0]['id'] if rows else '')
    return save_model_catalog(catalog)


def set_active_model(model_id: str) -> dict:
    catalog = load_model_catalog()
    item = get_item_by_id(model_id, catalog)
    if item is None:
        raise IntranetLlmError('找不到该模型配置')
    catalog['active_model_id'] = item['id']
    return save_model_catalog(catalog)


def load_ai_local() -> dict:
    catalog = load_model_catalog()
    if not catalog.get('items'):
        # Return a fresh list for the new metadata field; callers may edit the
        # loaded mapping before saving it.
        return normalize_ai_local({})
    return normalize_ai_local(get_active_item(catalog))


def save_ai_local(settings) -> dict:
    raw = settings if isinstance(settings, dict) else {}
    if _is_catalog(raw):
        incoming = normalize_catalog(raw)
        existing = load_model_catalog()
        old_by_id = {str(row.get('id') or ''): row for row in existing.get('items') or []}
        for row in incoming.get('items') or []:
            provider = provider_for_config(row)
            validate_profile_config(row, require_base_url=bool(row.get('enabled')))
            previous = old_by_id.get(str(row.get('id') or ''))
            if previous is not None and provider_for_config(previous) != provider:
                raise IntranetLlmError(
                    'Changing a model provider requires an explicit per-profile save; '
                    'the bulk legacy catalog path cannot transfer credentials.'
                )
        catalog = save_model_catalog(incoming)
        return normalize_ai_local(get_active_item(catalog))
    item = _normalize_item(raw)
    if raw.get('base_url'):
        try:
            item['base_url'] = canonical_base_url(
                item['base_url'], provider=provider_for_config(item)
            )
        except IntranetLlmError:
            pass
    catalog = load_model_catalog()
    if catalog.get('items'):
        active_id = str(raw.get('id') or catalog.get('active_model_id') or '')
        current = get_item_by_id(active_id, catalog) or get_active_item(catalog)
        item['id'] = str(current.get('id') or item['id'])
        item['name'] = str(raw.get('name') or current.get('name') or item['name'])
        if not raw.get('token') and current.get('token'):
            item['token'] = current.get('token')
        item['created_at'] = current.get('created_at') or item.get('created_at')
        same_provider = False
        try:
            same_provider = provider_for_config(current) == provider_for_config(item)
        except IntranetLlmError:
            pass
        token_action = 'replace' if raw.get('token') and same_provider else 'preserve'
        saved = upsert_model_item(item, make_active=True, token_action=token_action)
        return normalize_ai_local(saved)
    saved = upsert_model_item(
        item,
        make_active=True,
        token_action='replace' if raw.get('token') else 'preserve',
    )
    return normalize_ai_local(saved)


def decrypt_token(stored: str) -> str:
    text = str(stored or '')
    if not text:
        return ''
    try:
        from tools.secure_store import decrypt_secret
        return decrypt_secret(text)
    except Exception:
        return ''


def encrypt_token(plain: str) -> str:
    text = str(plain or '')
    if not text:
        return ''
    from tools.secure_store import encrypt_secret
    return encrypt_secret(text)


def is_enabled(settings=None) -> bool:
    cfg = settings if isinstance(settings, dict) else load_ai_local()
    return bool(cfg.get('enabled')) and bool(str(cfg.get('base_url') or '').strip())


def _hostname(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    return host


def host_allowed(host: str) -> tuple[bool, str]:
    raw = (host or '').strip().lower().rstrip('.')
    if raw.startswith('[') and raw.endswith(']'):
        raw = raw[1:-1]
    if not raw:
        return False, '缺少主机名'
    if raw in ('localhost', '127.0.0.1', '::1'):
        return True, ''
    try:
        ip = ipaddress.ip_address(raw)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True, ''
        return False, '只允许内网或本机地址，不能填写公网 IP'
    except ValueError:
        pass
    if raw in PUBLIC_MODEL_HOSTS:
        return False, '禁止公网模型地址'
    for blocked in PUBLIC_MODEL_HOSTS:
        if raw.endswith('.' + blocked):
            return False, '禁止公网模型地址'
    if any(hint in raw for hint in _PUBLIC_HINTS):
        return False, '禁止公网模型地址'
    return True, ''


def resolve_private_host(host: str) -> list[str]:
    """解析主机全部 IP；任一公网地址即拒绝（防 DNS rebinding）。"""
    allowed, reason = host_allowed(host)
    if not allowed:
        raise IntranetLlmError(reason)
    raw = (host or '').strip().lower().rstrip('.')
    try:
        ipaddress.ip_address(raw[1:-1] if raw.startswith('[') and raw.endswith(']') else raw)
        return [raw]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(raw, None)
    except socket.gaierror as exc:
        raise IntranetLlmError(f'无法解析主机名：{host}') from exc
    ips = []
    for info in infos:
        address = info[4][0] if info and info[4] else ''
        if address and address not in ips:
            ips.append(address)
    if not ips:
        raise IntranetLlmError(f'无法解析主机名：{host}')
    for ip in ips:
        ok, reason = host_allowed(ip)
        if not ok:
            raise IntranetLlmError(f'DNS 解析到非内网地址，已拒绝（{ip}）')
    return ips


def validate_base_url(url: str) -> str:
    text = str(url or '').strip()
    if not text:
        raise IntranetLlmError('请填写内网模型 Base URL')
    parsed = urlparse(text)
    if parsed.scheme not in ('http', 'https'):
        raise IntranetLlmError('Base URL 须以 http:// 或 https:// 开头')
    allowed, reason = host_allowed(parsed.hostname or '')
    if not allowed:
        raise IntranetLlmError(reason)
    return text.rstrip('/')


def canonical_base_url(url: str, provider='intranet') -> str:
    """完整 Chat Completions URL 归约到 /v1，便于再拼 /chat/completions。"""
    provider = normalize_provider(provider)
    if provider == 'deepseek':
        return validate_profile_base_url(url, provider)
    text = validate_profile_base_url(url, provider)
    parsed = urlparse(text)
    path = (parsed.path or '').rstrip('/')
    lower = path.lower()
    for suffix in _CHAT_SUFFIXES:
        if lower.endswith(suffix):
            path = path[: len(path) - len(suffix)]
            lower = path.lower()
            break
    rebuilt = parsed._replace(path=path or '/', query='', fragment='').geturl().rstrip('/')
    if rebuilt.endswith(':/') or rebuilt.endswith('://'):
        raise IntranetLlmError('Base URL 缺少路径，请包含 /v1')
    return rebuilt.rstrip('/')


class _FastConnectError(OSError):
    """TCP/TLS 建连超时（与慢模型响应超时区分，便于快速失败并明确提示）。"""


def _make_fast_connect_handlers(verify_ssl: bool, connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS):
    """构建带快速建连超时的 HTTP/HTTPS Handler，连上后立即恢复完整读超时。"""
    ctx = ssl.create_default_context() if verify_ssl else ssl._create_unverified_context()
    cap = max(0.5, float(connect_timeout or DEFAULT_CONNECT_TIMEOUT_SECONDS))

    class _FastHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            orig = self.timeout
            try:
                if orig is None or orig is socket._GLOBAL_DEFAULT_TIMEOUT:
                    self.timeout = cap
                else:
                    self.timeout = min(float(orig), cap)
                try:
                    super().connect()
                except (TimeoutError, socket.timeout) as exc:
                    raise _FastConnectError(f'建立连接超时（{self.timeout:.0f}s）') from exc
            finally:
                self.timeout = orig
                if self.sock is not None and orig is not None and orig is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    try:
                        self.sock.settimeout(orig)
                    except OSError:
                        pass

    class _FastHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            orig = self.timeout
            try:
                if orig is None or orig is socket._GLOBAL_DEFAULT_TIMEOUT:
                    self.timeout = cap
                else:
                    self.timeout = min(float(orig), cap)
                try:
                    super().connect()
                except (TimeoutError, socket.timeout) as exc:
                    raise _FastConnectError(f'建立连接超时（{self.timeout:.0f}s）') from exc
            finally:
                self.timeout = orig
                if self.sock is not None and orig is not None and orig is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    try:
                        self.sock.settimeout(orig)
                    except OSError:
                        pass

    class _FastHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_FastHTTPConnection, req)

    class _FastHTTPSHandler(urllib.request.HTTPSHandler):
        def __init__(self):
            super().__init__(context=ctx)

        def https_open(self, req):
            return self.do_open(_FastHTTPSConnection, req, context=self._context)

    return _FastHTTPHandler(), _FastHTTPSHandler()


def _direct_opener(verify_ssl: bool, *, connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS):
    """绕过系统代理；内网自签可关校验；TCP/TLS 建连快速失败。"""
    http_handler, https_handler = _make_fast_connect_handlers(verify_ssl, connect_timeout)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        http_handler,
        https_handler,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener_for_profile(cfg: dict, *, connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS):
    provider = provider_for_config(cfg)
    validate_profile_config(cfg, require_base_url=(provider == 'deepseek'))
    if provider == 'deepseek':
        http_handler, https_handler = _make_fast_connect_handlers(True, connect_timeout)
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            http_handler,
            https_handler,
            _NoRedirectHandler(),
        )
    return _direct_opener(bool(cfg.get('ssl_verify', True)), connect_timeout=connect_timeout)


def _join(base_url: str, suffix: str, provider='intranet') -> str:
    base = canonical_base_url(base_url, provider=provider) + '/'
    return urljoin(base, suffix.lstrip('/'))


def build_headers(cfg: dict) -> dict:
    """OpenAI 兼容：Bearer；应用标签仅在用户填写时带上。"""
    provider = provider_for_config(cfg)
    validate_profile_config(cfg, require_base_url=(provider == 'deepseek'))
    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }
    token = decrypt_token(cfg.get('token') or '')
    if provider == 'deepseek' and not token:
        raise IntranetLlmError('DeepSeek API key is required before making a request.')
    if anthropic_compat.protocol_for_config(cfg) == anthropic_compat.PROTOCOL_ANTHROPIC:
        headers.update(anthropic_compat.anthropic_headers(token))
    elif token:
        headers['Authorization'] = f'Bearer {token}'
    tag = '' if provider == 'deepseek' else str(cfg.get('app_tag') or '').strip()
    if tag:
        headers['X-LLM-Application-Tag'] = tag
    return headers


def redact_llm_error(message: str) -> str:
    from tools.sql_guard import redact_error
    return redact_error(message)


def _parse_sse_text(raw: str) -> str:
    parts = []
    for line in str(raw or '').splitlines():
        line = line.strip()
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if payload == '[DONE]':
            break
        try:
            obj = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        choices = obj.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue
        choice = choices[0]
        delta = choice.get('delta') if isinstance(choice.get('delta'), dict) else {}
        message = choice.get('message') if isinstance(choice.get('message'), dict) else {}
        text = delta.get('content') or message.get('content') or ''
        if text:
            parts.append(str(text))
    return ''.join(parts)


def _decode_body(raw: str, status: int) -> dict:
    text = str(raw or '').strip()
    if not text:
        return {}
    if text.startswith('data:'):
        content = _parse_sse_text(text)
        return {'choices': [{'message': {'content': content}}]}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise IntranetLlmError(
            f'响应不是 OpenAI 兼容 JSON（HTTP {status}）。可粘贴完整 /v1/chat/completions 地址。'
        ) from exc
    if not isinstance(data, dict):
        raise IntranetLlmError('响应格式无法识别')
    return data


def endpoint_url(cfg: dict, suffix: str) -> str:
    """按配置的协议拼接口地址：OpenAI 拼 /chat/completions，Anthropic 拼 /v1/messages。"""
    provider = provider_for_config(cfg)
    base_url = cfg.get('base_url') or ''
    if anthropic_compat.protocol_for_config(cfg) == anthropic_compat.PROTOCOL_ANTHROPIC:
        canonical = canonical_base_url(base_url, provider=provider)
        if suffix.strip('/') == 'models':
            return anthropic_compat.models_url(canonical)
        return anthropic_compat.messages_url(canonical)
    return _join(base_url, suffix, provider=provider)


class _StreamFallback(Exception):
    """The streaming attempt cannot be used. Callers retry without stream."""


class StreamIdleTimeout(IntranetLlmError):
    """No bytes arrived within the idle gap. Never triggers a silent blocking retry."""


class StreamInterrupted(_StreamFallback):
    """The read side closed or broke before the stream ended normally."""


_INCOMPLETE_STREAM = '流式响应中断，回答不完整'
_STREAM_REJECTED = re.compile(
    r'\bstream(?:ing)?\b[\'"]?\s*(?:(?:parameter|mode|option|field)\s+)?(?:is\s+)?'
    r'(?:unsupported|not (?:supported|allowed)|must (?:be )?false)'
    r'|\b(?:unsupported|unrecognized|unknown|unexpected)\s+'
    r'(?:(?:parameter|field|option)\s*[:=]?\s*)?[\'"]?stream(?:ing)?\b'
    r'|(?:不支持|不允许)\s*(?:开启|使用)?\s*流式|流式(?:模式|输出|响应)?\s*(?:不支持|未启用|不可用)',
    re.I,
)


_ThinkSplitter = ThinkTagStreamFilter


def _emit_delta(on_delta, kind: str, text: str) -> None:
    if on_delta is None or not text:
        return
    on_delta(kind, text)


def consume_openai_sse(chunks, on_delta=None, *, usage_out: dict | None = None) -> str:
    """Parse OpenAI SSE with :class:`ModelStreamParser` and split ``<think>`` tags.

    ``ModelStreamParser`` keeps ``<think>`` inside ordinary text on purpose, so
    the tag split stays here instead of a second SSE decoder.
    """

    parser = ModelStreamParser(
        reasoning_fields=('reasoning', 'thinking'),
        max_reasoning_bytes=16 * 1024 * 1024,
        max_text_bytes=16 * 1024 * 1024,
        max_tool_argument_bytes=4 * 1024 * 1024,
    )
    splitter = _ThinkSplitter()
    texts: list[str] = []
    saw_sse = False

    def take(item: dict) -> None:
        nonlocal saw_sse
        kind = str(item.get('kind') or '')
        if kind == 'usage':
            if isinstance(usage_out, dict) and isinstance(item.get('usage'), dict):
                usage_out.update(item['usage'])
            return
        if kind == 'turn_done':
            saw_sse = True
            return
        if kind == 'reasoning_delta':
            saw_sse = True
            _emit_delta(on_delta, 'reasoning', str(item.get('text') or ''))
            return
        if kind != 'text_delta':
            return
        saw_sse = True
        for part_kind, part in splitter.feed(str(item.get('text') or '')):
            if part_kind == 'text':
                texts.append(part)
            _emit_delta(on_delta, part_kind, part)

    def _stop(exc: BaseException) -> None:
        for part_kind, part in splitter.finish():
            if part_kind == 'text':
                texts.append(part)
            _emit_delta(on_delta, part_kind, part)
        # Visible text already delivered must not be retried; a second request
        # would bill the same answer again. The message stays fixed so thinking,
        # URLs and secrets cannot leak out of the failure.
        if ''.join(texts).strip():
            raise IntranetLlmError(_INCOMPLETE_STREAM) from None
        if isinstance(exc, StreamIdleTimeout):
            raise exc from None
        if isinstance(exc, SSEModelError):
            raise IntranetLlmError(redact_llm_error(str(exc))) from None
        if isinstance(exc, _StreamFallback):
            raise exc from None
        raise _StreamFallback('parse') from None

    try:
        for chunk in chunks:
            if not chunk:
                continue
            for item in parser.feed(chunk):
                take(item)
        for item in parser.finish():
            take(item)
        if saw_sse and not (parser.done or parser.finish_reason):
            raise StreamInterrupted('流式响应中断')
        for part_kind, part in splitter.finish():
            if part_kind == 'text':
                texts.append(part)
            _emit_delta(on_delta, part_kind, part)
    except (StreamIdleTimeout, StreamInterrupted, StreamingError) as exc:
        _stop(exc)
    if not saw_sse:
        raise _StreamFallback('not-sse')
    if isinstance(usage_out, dict) and isinstance(parser.usage, dict) and parser.usage:
        usage_out.update(parser.usage)
    return ''.join(texts).strip()


def iter_idle_chunks(read_chunk, *, idle_seconds: float, clock=None):
    """Yield chunks. The gap since the previous bytes, not the total time, times out."""

    now = time.monotonic if clock is None else clock
    last = now()
    while True:
        try:
            chunk = read_chunk()
        except (TimeoutError, socket.timeout) as exc:
            raise StreamIdleTimeout('流式响应空闲超时') from exc
        current = now()
        if idle_seconds is not None and (current - last) > float(idle_seconds):
            raise StreamIdleTimeout('流式响应空闲超时')
        if not chunk:
            return
        last = current
        yield chunk


def _response_socket(resp):
    return extract_response_socket(resp)


def _arm_idle_timeout(resp, seconds: float) -> None:
    """Socket timeout is the idle gap between reads, not a cap on the whole answer."""

    try:
        sock = _response_socket(resp)
        if sock is not None and seconds:
            sock.settimeout(float(seconds))
    except Exception:
        return


def _check_chat_cancelled(cancellation: CancellationToken | None) -> None:
    if cancellation is not None and cancellation.is_cancelled():
        raise ChatRequestCancelled('模型请求已停止')


@contextmanager
def _cancelable_chat_response(response, cancellation: CancellationToken | None):
    if cancellation is None:
        yield
        return
    _check_chat_cancelled(cancellation)
    finished = threading.Event()

    def close_on_cancel():
        while not finished.wait(0.05):
            if cancellation.is_cancelled():
                # A blocked read holds the response's buffer lock. Closing
                # the underlying handle also wakes a pending Winsock read.
                force_close_http_response(response)
                return

    watcher = threading.Thread(target=close_on_cancel, name='pengtools-chat-cancel', daemon=True)
    watcher.start()
    try:
        yield
    except Exception:
        _check_chat_cancelled(cancellation)
        raise
    finally:
        finished.set()
    _check_chat_cancelled(cancellation)


def _open_http(cfg: dict, method: str, suffix: str, body, timeout: int):
    provider = provider_for_config(cfg)
    if not cfg.get('enabled'):
        raise IntranetLlmError('模型服务配置未启用')
    validate_profile_config(cfg, require_base_url=True)
    anthropic = anthropic_compat.protocol_for_config(cfg) == anthropic_compat.PROTOCOL_ANTHROPIC
    url = endpoint_url(cfg, suffix)
    request_body = body
    if anthropic and body is not None and suffix.strip('/') == 'chat/completions':
        request_body = anthropic_compat.to_anthropic_request(
            body, default_max_tokens=int(cfg.get('max_tokens') or anthropic_compat.DEFAULT_MAX_TOKENS),
        )
    if provider == 'intranet':
        resolve_private_host(_hostname(url))
    payload = None
    headers = build_headers(cfg)
    if request_body is not None:
        payload = json.dumps(request_body, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        opener = opener_for_profile(cfg)
        return opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            detail = redact_llm_error(exc.read().decode('utf-8', errors='replace')[:400])
        except Exception:
            detail = str(exc)
        err = _IntranetHttpError(exc.code, detail or str(exc.reason or ''))
        err.diagnostic = classify_llm_error(status_code=exc.code, gateway_hint=detail, exc=exc)
        raise err from exc
    except urllib.error.URLError as exc:
        reason = redact_llm_error(str(exc.reason or exc))
        err = IntranetLlmError(f'无法连接内网模型：{reason}')
        err.diagnostic = classify_llm_error(message=f'无法连接内网模型：{reason}', exc=exc)
        raise err from exc
    except TimeoutError as exc:
        err = IntranetLlmError(f'模型响应超时（{timeout}s）')
        err.diagnostic = classify_llm_error(message=str(err), exc=exc)
        raise err from exc
    except IntranetLlmError:
        raise
    except Exception as exc:
        msg = redact_llm_error(str(exc))
        err = IntranetLlmError(msg)
        err.diagnostic = classify_llm_error(message=msg, exc=exc)
        raise err from exc


def _request(cfg: dict, method: str, suffix: str, body=None, *, cancellation: CancellationToken | None = None) -> dict:
    timeout = int(cfg.get('timeout_seconds') or 120)
    anthropic = anthropic_compat.protocol_for_config(cfg) == anthropic_compat.PROTOCOL_ANTHROPIC
    try:
        _check_chat_cancelled(cancellation)
        with _open_http(cfg, method, suffix, body, timeout) as resp, _cancelable_chat_response(resp, cancellation):
            raw = resp.read().decode('utf-8', errors='replace')
            status = getattr(resp, 'status', 200)
    except IntranetLlmError:
        raise
    except TimeoutError as exc:
        raise IntranetLlmError(f'连接超时（{timeout}s）') from exc
    except Exception as exc:
        raise IntranetLlmError(redact_llm_error(str(exc))) from exc
    if anthropic:
        return _decode_anthropic_body(raw, status)
    return _decode_body(raw, status)


def _completion_text(data: dict) -> str:
    choices = data.get('choices') if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        err = data.get('error') if isinstance(data, dict) else None
        if isinstance(err, dict) and err.get('message'):
            raise IntranetLlmError(str(err['message']))
        raise IntranetLlmError('模型没有返回内容')
    message = choices[0].get('message') if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise IntranetLlmError('模型返回无法解析')
    content = message.get('content')
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get('type') == 'text':
                parts.append(str(item.get('text') or ''))
            elif isinstance(item, str):
                parts.append(item)
        content = ''.join(parts)
    splitter = _ThinkSplitter()
    segments = splitter.feed(str(content or '')) + splitter.finish()
    text = ''.join(part for kind, part in segments if kind == 'text').strip()
    if not text:
        raise IntranetLlmError('模型返回为空')
    return text


def _completion_from_request(
    cfg: dict,
    body: dict,
    cancellation: CancellationToken | None = None,
    *,
    usage_out: dict | None = None,
) -> str:
    payload = dict(body)
    payload['stream'] = False
    data = _request(cfg, 'POST', 'chat/completions', payload, cancellation=cancellation)
    if isinstance(usage_out, dict) and isinstance(data, dict) and isinstance(data.get('usage'), dict):
        usage_out.update(data['usage'])
    return _completion_text(data)


def _finish_stream(
    cfg: dict,
    body: dict,
    on_delta=None,
    *,
    cancellation: CancellationToken | None = None,
    usage_out: dict | None = None,
) -> str:
    timeout = int(cfg.get('timeout_seconds') or 120)
    stream_body = dict(body)
    stream_body['stream'] = True
    _check_chat_cancelled(cancellation)
    with _open_http(cfg, 'POST', 'chat/completions', stream_body, timeout) as resp, _cancelable_chat_response(resp, cancellation):
        _arm_idle_timeout(resp, timeout)
        reader = getattr(resp, 'read1', None) or resp.read

        def read_chunk():
            _check_chat_cancelled(cancellation)
            try:
                return reader(8192) or b''
            except (TimeoutError, socket.timeout):
                raise StreamIdleTimeout('流式响应空闲超时') from None
            except (http.client.IncompleteRead, http.client.HTTPException, OSError):
                raise StreamInterrupted('流式响应中断') from None

        try:
            chunks = iter_idle_chunks(read_chunk, idle_seconds=timeout)
            first = next((chunk for chunk in chunks if chunk.strip()), b'')
            if first.lstrip().startswith(b'{'):
                raw = bytearray(first)
                for chunk in chunks:
                    raw.extend(chunk)
                    if len(raw) > 16 * 1024 * 1024:
                        raise IntranetLlmError('模型响应超过本机读取上限')
                decoded = _decode_body(raw.decode('utf-8'), getattr(resp, 'status', 200))
                if isinstance(usage_out, dict) and isinstance(decoded, dict) and isinstance(decoded.get('usage'), dict):
                    usage_out.update(decoded['usage'])
                text = _completion_text(decoded)
            else:
                text = consume_openai_sse(chain((first,), chunks), on_delta=on_delta, usage_out=usage_out)
        except IntranetLlmError:
            raise
        except _StreamFallback:
            raise
        except Exception:
            raise StreamInterrupted('流式响应中断') from None
    if not text:
        raise _StreamFallback('empty')
    return text


def _decode_anthropic_body(raw: str, status: int) -> dict:
    """Anthropic 响应（SSE 或 JSON）统一转成 OpenAI 形状，复用后续解析。"""
    text = str(raw or '').strip()
    if not text:
        return {}
    if text.startswith(('event:', 'data:')):
        translated = anthropic_compat.translate_stream_text(text)
        for line in translated.splitlines():
            payload = line[5:].strip() if line.startswith('data:') else ''
            if payload.startswith('{"error"'):
                try:
                    message = json.loads(payload)['error'].get('message')
                except (ValueError, KeyError, AttributeError):
                    message = ''
                raise IntranetLlmError(redact_llm_error(str(message or '模型网关返回错误')))
        return _decode_body(translated, status)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise IntranetLlmError(f'响应不是 Anthropic 兼容 JSON（HTTP {status}）') from exc
    converted = anthropic_compat.from_anthropic_response(data)
    if not converted:
        raise IntranetLlmError('响应格式无法识别')
    return converted


def _cfg_for_call(cfg=None, model_config_id: str | None = None) -> dict:
    if model_config_id:
        item = get_item_by_id(model_config_id)
        if item is None:
            raise IntranetLlmError('找不到该模型配置')
        return normalize_ai_local(item)
    if isinstance(cfg, dict):
        return normalize_ai_local(cfg)
    return load_ai_local()


def list_models(cfg=None, model_config_id: str | None = None) -> list[str]:
    """先 GET /models；网关没有该接口时改走 Chat Completions 探测。"""
    cfg = _cfg_for_call(cfg, model_config_id)
    names = []
    try:
        head_cfg = dict(cfg)
        head_cfg['timeout_seconds'] = min(8, int(cfg.get('timeout_seconds') or 120))
        data = _request(head_cfg, 'GET', 'models')
        items = data.get('data')
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    name = str(item.get('id') or item.get('name') or '').strip()
                else:
                    name = str(item or '').strip()
                if name and name not in names:
                    names.append(name)
    except IntranetLlmError:
        names = []
    if names:
        return names
    fallback_model = DEEPSEEK_DEFAULT_MODEL if provider_for_config(cfg) == 'deepseek' else INTRANET_DEFAULT_MODEL
    model = str(cfg.get('model') or fallback_model).strip() or fallback_model
    ping = dict(cfg)
    ping['model'] = model
    ping['max_tokens'] = 16
    chat_completions([{'role': 'user', 'content': 'ping'}], cfg=ping)
    return [model]


def _scrub_nested_value(value, redact_fn, *, depth: int = 0):
    if depth >= 10:
        return value
    if isinstance(value, str):
        return redact_fn(value)
    if isinstance(value, list):
        return [_scrub_nested_value(item, redact_fn, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            if is_sensitive_name(k, frozenset()):
                cleaned[k] = '[敏感字段已隐藏]' if v not in (None, '') else v
            else:
                cleaned[k] = _scrub_nested_value(v, redact_fn, depth=depth + 1)
        return cleaned
    return value


def _scrub_tool_arguments(raw_args, redact_fn):
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if stripped.startswith('{') and stripped.endswith('}'):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return redact_fn(raw_args)
            if isinstance(parsed, dict):
                return json.dumps(_scrub_nested_value(parsed, redact_fn), ensure_ascii=False)
        return redact_fn(raw_args)
    if isinstance(raw_args, (dict, list)):
        return _scrub_nested_value(raw_args, redact_fn)
    return raw_args


def scrub_chat_messages(messages: list[dict]) -> list[dict]:
    from tools.app_logging import redact_text

    result = []
    for message in messages:
        if not isinstance(message, dict):
            result.append(message)
            continue
        copy_msg = dict(message)
        content = copy_msg.get('content')
        if isinstance(content, str):
            copy_msg['content'] = redact_text(content)
        elif isinstance(content, list):
            blocks = []
            for block in content:
                if isinstance(block, dict):
                    bcopy = dict(block)
                    if isinstance(bcopy.get('text'), str):
                        bcopy['text'] = redact_text(bcopy['text'])
                    if 'input' in bcopy:
                        bcopy['input'] = _scrub_tool_arguments(bcopy['input'], redact_text)
                    if isinstance(bcopy.get('content'), (str, list, dict)):
                        bcopy['content'] = _scrub_nested_value(bcopy['content'], redact_text)
                    blocks.append(bcopy)
                elif isinstance(block, str):
                    blocks.append(redact_text(block))
                else:
                    blocks.append(block)
            copy_msg['content'] = blocks

        if isinstance(copy_msg.get('reasoning'), str):
            copy_msg['reasoning'] = redact_text(copy_msg['reasoning'])
        if isinstance(copy_msg.get('reasoning_content'), str):
            copy_msg['reasoning_content'] = redact_text(copy_msg['reasoning_content'])

        tool_calls = copy_msg.get('tool_calls')
        if isinstance(tool_calls, list):
            cleaned_calls = []
            for call in tool_calls:
                if not isinstance(call, dict):
                    cleaned_calls.append(call)
                    continue
                ccopy = dict(call)
                fn = ccopy.get('function')
                if isinstance(fn, dict):
                    fcopy = dict(fn)
                    if 'arguments' in fcopy:
                        fcopy['arguments'] = _scrub_tool_arguments(fcopy['arguments'], redact_text)
                    ccopy['function'] = fcopy
                if 'arguments' in ccopy:
                    ccopy['arguments'] = _scrub_tool_arguments(ccopy['arguments'], redact_text)
                cleaned_calls.append(ccopy)
            copy_msg['tool_calls'] = cleaned_calls

        fn_call = copy_msg.get('function_call')
        if isinstance(fn_call, dict):
            fcopy = dict(fn_call)
            if 'arguments' in fcopy:
                fcopy['arguments'] = _scrub_tool_arguments(fcopy['arguments'], redact_text)
            copy_msg['function_call'] = fcopy

        result.append(copy_msg)
    return result


def chat_completions(messages: list[dict], cfg=None, model_config_id: str | None = None, on_delta=None,
                     *, cancellation: CancellationToken | None = None, usage_out: dict | None = None) -> str:
    """Return the full visible answer. ``on_delta(kind, text)`` receives live pieces.

    ``kind`` is ``reasoning`` or ``text``. Callers that omit ``on_delta`` still
    receive one complete string. Anthropic gateways and unusable streams use
    the non-streaming request.
    """

    started = time.perf_counter()
    _check_chat_cancelled(cancellation)
    cfg = _cfg_for_call(cfg, model_config_id)
    provider = provider_for_config(cfg)
    default_model = DEEPSEEK_DEFAULT_MODEL if provider == 'deepseek' else INTRANET_DEFAULT_MODEL
    model = str(cfg.get('model') or '').strip() or default_model
    body = {
        'model': model,
        'messages': messages,
        'temperature': 0.1,
        'max_tokens': int(cfg.get('max_tokens') or 8192),
        'stream': True,
    }
    if provider == 'deepseek':
        body['thinking'] = {'type': 'enabled'}
    try:
        if anthropic_compat.protocol_for_config(cfg) == anthropic_compat.PROTOCOL_ANTHROPIC:
            answer = _completion_from_request(cfg, body, cancellation, usage_out=usage_out)
        else:
            try:
                answer = _finish_stream(cfg, body, on_delta=on_delta, cancellation=cancellation, usage_out=usage_out)
            except _IntranetHttpError as exc:
                _check_chat_cancelled(cancellation)
                if exc.status_code not in {400, 406, 415, 422, 501} or not _STREAM_REJECTED.search(exc.detail):
                    raise
                if isinstance(usage_out, dict):
                    usage_out.clear()
                answer = _completion_from_request(cfg, body, cancellation, usage_out=usage_out)
            except _StreamFallback:
                if isinstance(usage_out, dict):
                    usage_out.clear()
                answer = _completion_from_request(cfg, body, cancellation, usage_out=usage_out)
    except ChatRequestCancelled:
        raise
    except Exception as exc:
        if cancellation is not None and cancellation.is_cancelled():
            raise
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        diag = classify_llm_error(exc=exc, message=str(exc))
        try:
            setattr(exc, 'diagnostic', diag)
        except Exception:
            pass
        record_model_failure(cfg, diag, elapsed_ms=elapsed_ms)
        raise
    record_model_ok(cfg, elapsed_ms=int((time.perf_counter() - started) * 1000))
    return answer


def probe_tool_capability(cfg=None, model_config_id: str | None = None) -> dict:
    """Non-destructively probe whether the configured model gateway accepts OpenAI native tools.

    Never writes to disk or mutates saved configuration; callers decide how to present
    the recommendation to the user.
    """
    started = time.perf_counter()
    target = _cfg_for_call(cfg, model_config_id)
    probe = dict(target)
    probe['enabled'] = True
    probe['timeout_seconds'] = min(10, int(target.get('timeout_seconds') or 120))
    provider = provider_for_config(probe)
    default_model = DEEPSEEK_DEFAULT_MODEL if provider == 'deepseek' else INTRANET_DEFAULT_MODEL
    model = str(probe.get('model') or '').strip() or default_model
    body = {
        'model': model,
        'messages': [
            {
                'role': 'user',
                'content': 'Please call the ping_check tool with echo="ok".',
            },
        ],
        'tools': [
            {
                'type': 'function',
                'function': {
                    'name': 'ping_check',
                    'description': 'Health check tool for verifying native function calling.',
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'echo': {'type': 'string', 'description': 'Echo token'},
                        },
                        'required': [],
                    },
                },
            },
        ],
        'temperature': 0.0,
        'max_tokens': 64,
        'stream': False,
    }
    try:
        canonical_base_url(probe.get('base_url') or '', provider=provider)
        data = _request(probe, 'POST', 'chat/completions', body)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        choices = data.get('choices') if isinstance(data, dict) else None
        message = choices[0].get('message') if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        tool_calls = message.get('tool_calls') if isinstance(message, dict) else None
        triggered = isinstance(tool_calls, list) and len(tool_calls) > 0
        return {
            'ok': True,
            'supported': True,
            'triggered': triggered,
            'recommended': 'native_tools',
            'elapsed_ms': elapsed_ms,
            'detail': (
                '网关支持原生工具调用（模型已返回 tool_calls）'
                if triggered else
                '网关接受原生 tools 参数（可切换为「原生工具调用」后验证）'
            ),
        }
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return {
            'ok': False,
            'supported': False,
            'triggered': False,
            'recommended': 'unknown',
            'elapsed_ms': elapsed_ms,
            'detail': redact_llm_error(str(exc)),
        }


def ping_model(cfg=None, model_config_id: str | None = None) -> dict:
    started = time.perf_counter()
    target = _cfg_for_call(cfg, model_config_id)
    probe = dict(target)
    probe['enabled'] = True
    probe['max_tokens'] = 16
    probe['timeout_seconds'] = min(8, int(target.get('timeout_seconds') or 120))
    try:
        canonical_base_url(probe.get('base_url') or '', provider=provider_for_config(probe))
        chat_completions([{'role': 'user', 'content': 'ping'}], cfg=probe)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        record_model_ok(target, elapsed_ms=elapsed_ms)
        return {
            'ok': True,
            'elapsed_ms': elapsed_ms,
            'model': str(target.get('model') or ''),
            'name': str(target.get('name') or ''),
            'error': '',
            'error_kind': '',
            'diagnostic': None,
        }
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        diag = classify_llm_error(exc=exc, message=str(exc))
        record_model_failure(target, diag, elapsed_ms=elapsed_ms)
        return {
            'ok': False,
            'elapsed_ms': elapsed_ms,
            'model': str(target.get('model') or ''),
            'name': str(target.get('name') or ''),
            'error': redact_llm_error(str(exc)),
            'error_kind': diag.kind,
            'diagnostic': diag,
        }
