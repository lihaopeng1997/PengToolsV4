# -*- coding: utf-8 -*-
"""统一大模型错误分类、快速建连超时常量与进程内共享健康态缓存。

供 ``tools/intranet_llm.py``、``tools/agent_core/model_adapter.py``、
``tools/workbench/runtime.py`` 以及上层 UI 横幅共用。

本模块严格属于 ``tools/`` 层，不导入 ``ui``、``panels`` 或 Qt。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import socket
import threading
import time
from typing import Any, Iterable, Mapping
import urllib.error


DEFAULT_CONNECT_TIMEOUT_SECONDS = 6.0
DEFAULT_OUTAGE_TTL_SECONDS = 90.0

ERR_NO_MODEL = 'no_model'
ERR_UNREACHABLE = 'unreachable'
ERR_GATEWAY_DOWN = 'gateway_down'
ERR_AUTH = 'auth_error'
ERR_RATE_LIMITED = 'rate_limited'
ERR_MODEL_NOT_FOUND = 'model_not_found'
ERR_CONTEXT_OVERFLOW = 'context_overflow'
ERR_REQUEST_REJECTED = 'request_rejected'
ERR_TIMEOUT = 'timeout'
ERR_INTERRUPTED = 'interrupted'

_OUTAGE_KINDS = frozenset({
    ERR_NO_MODEL,
    ERR_UNREACHABLE,
    ERR_GATEWAY_DOWN,
    ERR_AUTH,
    ERR_RATE_LIMITED,
    ERR_MODEL_NOT_FOUND,
})

_HTTP_STATUS_RE = re.compile(r'\bHTTP\s*([45]\d{2})\b', re.I)
_UNREACHABLE_HINTS = (
    'connection refused',
    'actively refused',
    'winerror 10061',
    'errno 111',
    'winerror 10060',
    'winerror 10051',
    'winerror 10065',
    'winerror 11001',
    'getaddrinfo failed',
    'name or service not known',
    'nodename nor servname',
    'no route to host',
    'network is unreachable',
    'cannot connect to intranet model',
    '无法连接内网模型',
    '无法解析主机名',
    '建立连接超时',
    'connect timeout',
    'failed to establish a new connection',
)
_TIMEOUT_HINTS = (
    'timed out',
    'timeout',
    '超时',
    'modelidletimeout',
    'modeldeadlineexceeded',
)
_MODEL_NOT_FOUND_HINTS = (
    'model_not_found',
    'model not found',
    'does not exist',
    'unknown model',
    'no such model',
    '模型不存在',
    '未找到模型',
)
_AUTH_HINTS = (
    'unauthorized',
    'invalid api key',
    'invalid_api_key',
    'authentication_error',
    'permission_error',
    'forbidden',
    '鉴权失败',
    'api key',
)
_RATE_LIMIT_HINTS = (
    'rate_limit',
    'rate limit',
    'too many requests',
    'quota exceeded',
    'insufficient_quota',
    '限流',
)


@dataclass(frozen=True, slots=True)
class LlmDiagnostic:
    """面向用户与 UI 横幅的结构化模型诊断结果（不含任何敏感凭据）。"""

    kind: str
    title_zh: str
    title_en: str
    guidance_zh: str
    guidance_en: str
    status_code: int | None = None
    detail: str = ''
    is_outage: bool = False
    retryable: bool = True

    def title(self, language: str = 'zh') -> str:
        return self.title_en if str(language or '').lower().startswith('en') else self.title_zh

    def guidance(self, language: str = 'zh') -> str:
        return self.guidance_en if str(language or '').lower().startswith('en') else self.guidance_zh

    def format_message(self, language: str = 'zh') -> str:
        zh = not str(language or '').lower().startswith('en')
        head = self.title(language)
        guide = self.guidance(language)
        if self.detail:
            prefix = '网关返回：' if zh else 'Gateway detail: '
            return f'{head}。\n{prefix}{self.detail}\n\n{guide}'
        return f'{head}。{guide}'


@dataclass(frozen=True, slots=True)
class ModelHealthEntry:
    """单个模型配置的进程内健康态快照。"""

    model_key: str
    model_id: str
    model_name: str
    status: str  # 'healthy' | 'degraded' | 'down'
    consecutive_failures: int
    last_error: LlmDiagnostic | None
    last_checked_at: float
    last_ok_at: float | None = None
    elapsed_ms: int | None = None


_INLINE_TOKEN_RE = re.compile(
    r'(?:Bearer\s+[A-Za-z0-9._\-]{8,}|\bsk-[A-Za-z0-9._\-]{8,})',
    re.I,
)


_HTML_TAG_RE = re.compile(r'<[^>]+>')


def _redact_detail(text: str, *, max_chars: int = 240) -> str:
    raw = str(text or '').strip()
    if not raw:
        return ''
    try:
        from tools.sql_guard import redact_error
        raw = redact_error(raw)
    except Exception:
        pass
    raw = _INLINE_TOKEN_RE.sub('[***]', raw)
    # Strip raw HTML gateway pages (e.g. Nginx 413/502/504 HTML) into readable plain text
    if '<html' in raw.lower() or '<body' in raw.lower() or '<title' in raw.lower():
        raw = re.sub(r'<head\b[^>]*>.*?</head>', ' ', raw, flags=re.I | re.S)
        raw = _HTML_TAG_RE.sub(' ', raw)
    raw = re.sub(r'\s+', ' ', raw).strip()
    if len(raw) > max_chars:
        raw = raw[:max_chars - 1].rstrip() + '…'
    return raw


def _is_context_overflow(status_code: int | None, combined: str) -> bool:
    try:
        from tools.agent_core.token_estimator import is_context_overflow_hint
        if is_context_overflow_hint(status_code, combined):
            return True
    except Exception:
        pass
    low = combined.lower()
    return status_code == 413 or (
        status_code in (400, 422)
        and any(k in low for k in ('context length', 'too many tokens', 'maximum context', '上下文长度', '超出最大'))
    )


def _extract_status_code(status_code: int | None, exc: BaseException | None, text: str) -> int | None:
    if isinstance(status_code, int) and 100 <= status_code <= 599:
        return status_code
    if exc is not None:
        for attr in ('status_code', 'code'):
            val = getattr(exc, attr, None)
            if isinstance(val, int) and 100 <= val <= 599:
                return val
        cause = getattr(exc, '__cause__', None)
        if cause is not None and cause is not exc:
            nested = _extract_status_code(None, cause, '')
            if nested is not None:
                return nested
    m = _HTTP_STATUS_RE.search(text or '')
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return None


def _is_unreachable_exc(exc: BaseException | None) -> bool:
    cur = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (ConnectionRefusedError, socket.gaierror)):
            return True
        if isinstance(cur, urllib.error.URLError) and not isinstance(cur, urllib.error.HTTPError):
            reason = getattr(cur, 'reason', None)
            if isinstance(reason, (ConnectionRefusedError, socket.gaierror, OSError)):
                return True
            if isinstance(reason, str) and any(h in reason.lower() for h in _UNREACHABLE_HINTS):
                return True
        cur = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
    return False


def classify_llm_error(
    *,
    status_code: int | None = None,
    message: str = '',
    exc: BaseException | None = None,
    gateway_hint: str = '',
) -> LlmDiagnostic:
    """将底层异常、HTTP 状态码与网关文本统一归类为面向用户的诊断结果。"""
    if exc is not None:
        existing = getattr(exc, 'diagnostic', None)
        if isinstance(existing, LlmDiagnostic):
            return existing

    raw_parts = [str(gateway_hint or '').strip(), str(message or '').strip()]
    if exc is not None:
        raw_parts.append(str(exc))
        hint_attr = getattr(exc, 'gateway_hint', '')
        if hint_attr:
            raw_parts.insert(0, str(hint_attr))
    combined = ' '.join(p for p in raw_parts if p).strip()
    low = combined.lower()
    code = _extract_status_code(status_code, exc, combined)
    detail = _redact_detail(gateway_hint or (getattr(exc, 'gateway_hint', '') if exc is not None else '') or message)

    # 1. 未配置/未启用模型
    if any(k in low for k in ('模型服务配置未启用', 'model profile is disabled', 'model is not configured', '请填写内网模型 base url')):
        return LlmDiagnostic(
            kind=ERR_NO_MODEL,
            title_zh='当前模型未启用或配置不完整',
            title_en='Model is disabled or incomplete',
            guidance_zh='请前往「设置 → 模型」检查启用开关与 Base URL，或切换到其他已启用的模型。',
            guidance_en='Open Settings → Model Service to enable a profile and check its Base URL.',
            status_code=code,
            detail=detail,
            is_outage=True,
            retryable=False,
        )

    # 2. 服务端宕机 / 网关不可用 (5xx)
    if isinstance(code, int) and code >= 500:
        return LlmDiagnostic(
            kind=ERR_GATEWAY_DOWN,
            title_zh=f'内网模型服务异常（HTTP {code}）',
            title_en=f'Model service unavailable (HTTP {code})',
            guidance_zh='模型网关或后端推理服务可能正在重启、过载或宕机；可稍后重试、切换备用模型或联系内网维护人员。',
            guidance_en='The model gateway or inference backend may be down or overloaded. Retry later or switch to a fallback model.',
            status_code=code,
            detail=detail,
            is_outage=True,
            retryable=True,
        )

    # 3. 鉴权失败 (401 / 403)
    if code in (401, 403) or (code is None and any(h in low for h in _AUTH_HINTS)):
        suffix = f'（HTTP {code}）' if code else ''
        suffix_en = f' (HTTP {code})' if code else ''
        return LlmDiagnostic(
            kind=ERR_AUTH,
            title_zh=f'模型网关鉴权失败{suffix}',
            title_en=f'Model authentication failed{suffix_en}',
            guidance_zh='API Token 可能已过期、被回收或无权访问该模型，请前往「设置 → 模型」更新 Token 或切换备用模型。',
            guidance_en='Your API token may be invalid or expired. Update it in Settings → Model Service or switch models.',
            status_code=code,
            detail=detail,
            is_outage=True,
            retryable=False,
        )

    # 4. 限流 / 配额 (429)
    if code == 429 or any(h in low for h in _RATE_LIMIT_HINTS):
        return LlmDiagnostic(
            kind=ERR_RATE_LIMITED,
            title_zh='模型服务请求受限（HTTP 429）' if code == 429 else '模型服务触发限流或配额不足',
            title_en='Model service rate limited (HTTP 429)' if code == 429 else 'Model service rate limited',
            guidance_zh='当前并发较高或配额已满，请稍后重试，或一键切换到其他备用模型。',
            guidance_en='Rate limit or quota reached. Wait briefly to retry or switch to a fallback model.',
            status_code=code or 429,
            detail=detail,
            is_outage=True,
            retryable=True,
        )

    # 5. 模型不存在 / 已下线 (404 或明确关键词)
    if code == 404 or any(h in low for h in _MODEL_NOT_FOUND_HINTS):
        suffix = f'（HTTP {code}）' if code else ''
        suffix_en = f' (HTTP {code})' if code else ''
        return LlmDiagnostic(
            kind=ERR_MODEL_NOT_FOUND,
            title_zh=f'模型未找到或接口路径无效{suffix}',
            title_en=f'Model or endpoint not found{suffix_en}',
            guidance_zh='内网可能已下线或更名该模型，或协议（OpenAI / Anthropic）与地址不匹配，请前往「设置 → 模型」重新探测。',
            guidance_en='The model may have been renamed/removed or the protocol/URL is mismatched. Re-probe in Settings → Model Service.',
            status_code=code,
            detail=detail,
            is_outage=True,
            retryable=False,
        )

    # 6. 请求体 / 上下文超限 (400 / 413 / 422)
    if _is_context_overflow(code, combined):
        suffix = f'（HTTP {code}）' if code else ''
        suffix_en = f' (HTTP {code})' if code else ''
        is_gateway_body_limit = (
            code == 413
            and any(k in low for k in ('request entity too large', 'payload too large', 'nginx', 'client_max_body_size'))
        )
        if is_gateway_body_limit:
            return LlmDiagnostic(
                kind=ERR_CONTEXT_OVERFLOW,
                title_zh=f'单次请求体积超出内网网关限制{suffix}',
                title_en=f'Request body too large for gateway{suffix_en}',
                guidance_zh='常见原因为图片载荷或超长历史触发网关体积上限（如 Nginx 默认 1 MB）。请减少单轮图片数量、新建对话，或联系运维调大网关 client_max_body_size。',
                guidance_en='The gateway rejected the payload size (e.g. Nginx default 1 MB limit). Attach fewer images, start a new chat, or ask ops to raise client_max_body_size.',
                status_code=code,
                detail=detail,
                is_outage=False,
                retryable=False,
            )
        return LlmDiagnostic(
            kind=ERR_CONTEXT_OVERFLOW,
            title_zh=f'对话上下文超出模型上限{suffix}',
            title_en=f'Context length exceeded{suffix_en}',
            guidance_zh='建议新建对话，或在「设置 → 模型」中将该模型的上下文窗口调小（如 32K / 64K）以便提前自动压缩。',
            guidance_en='Start a new conversation or lower this model\'s context window in Settings → Model Service.',
            status_code=code,
            detail=detail,
            is_outage=False,
            retryable=False,
        )

    # 7. 其它客户端请求拒绝 (400 / 422)
    if code in (400, 422):
        return LlmDiagnostic(
            kind=ERR_REQUEST_REJECTED,
            title_zh=f'模型网关拒绝了本次请求（HTTP {code}）',
            title_en=f'Model gateway rejected the request (HTTP {code})',
            guidance_zh='请核对网关返回信息，或前往「设置 → 模型」检查协议类型与模型名称。',
            guidance_en='Check the gateway error details or verify protocol and model name in Settings → Model Service.',
            status_code=code,
            detail=detail,
            is_outage=False,
            retryable=False,
        )

    # 8. 网络不可达 / 建连被拒 / DNS 失败 / 建连超时
    if _is_unreachable_exc(exc) or any(h in low for h in _UNREACHABLE_HINTS):
        return LlmDiagnostic(
            kind=ERR_UNREACHABLE,
            title_zh='无法连接内网模型服务',
            title_en='Cannot reach intranet model service',
            guidance_zh='服务可能已宕机、未连入公司内网/VPN 或端口不可达；可检查网络后重试，或切换其他可用模型。',
            guidance_en='The model service may be down or unreachable on the current network/VPN. Retry or switch to another model.',
            status_code=code,
            detail=detail,
            is_outage=True,
            retryable=True,
        )

    # 9. 响应/等待超时
    if isinstance(exc, TimeoutError) or any(h in low for h in _TIMEOUT_HINTS):
        return LlmDiagnostic(
            kind=ERR_TIMEOUT,
            title_zh='模型响应超时',
            title_en='Model response timed out',
            guidance_zh='模型可能负载较高或生成耗时较长，请稍后重试、调大超时时间或切换到响应更快的模型。',
            guidance_en='The model may be busy or slow. Retry, increase the timeout, or switch to a faster model.',
            status_code=code,
            detail=detail,
            is_outage=False,
            retryable=True,
        )

    # 10. 其它流中断或未知通信异常
    return LlmDiagnostic(
        kind=ERR_INTERRUPTED,
        title_zh='模型通信中断',
        title_en='Model communication interrupted',
        guidance_zh='本次请求未能完整返回，请重试；若持续失败可点击「测试连通」或前往「设置 → 模型」检查服务状态。',
        guidance_en='The request did not finish cleanly. Retry or check connectivity in Settings → Model Service.',
        status_code=code,
        detail=detail,
        is_outage=False,
        retryable=True,
    )


# ── 进程内共享健康态缓存 ────────────────────────────────────────────────────


_HEALTH_LOCK = threading.RLock()
_HEALTH_STORE: dict[str, ModelHealthEntry] = {}


def model_health_key(cfg_or_id: Mapping[str, Any] | str | None) -> str:
    if isinstance(cfg_or_id, str):
        return cfg_or_id.strip()
    if isinstance(cfg_or_id, Mapping):
        mid = str(cfg_or_id.get('id') or '').strip()
        if mid:
            return mid
        url = str(cfg_or_id.get('base_url') or '').strip().rstrip('/').lower()
        model = str(cfg_or_id.get('model') or '').strip().lower()
        if url or model:
            return f'{url}|{model}'
    return ''


def record_model_ok(
    cfg_or_id: Mapping[str, Any] | str | None,
    *,
    elapsed_ms: int | None = None,
    now: float | None = None,
) -> ModelHealthEntry | None:
    key = model_health_key(cfg_or_id)
    if not key:
        return None
    ts = time.monotonic() if now is None else float(now)
    name = str(cfg_or_id.get('name') or cfg_or_id.get('model') or '') if isinstance(cfg_or_id, Mapping) else ''
    mid = str(cfg_or_id.get('id') or '') if isinstance(cfg_or_id, Mapping) else key
    entry = ModelHealthEntry(
        model_key=key,
        model_id=mid,
        model_name=name,
        status='healthy',
        consecutive_failures=0,
        last_error=None,
        last_checked_at=ts,
        last_ok_at=ts,
        elapsed_ms=elapsed_ms,
    )
    with _HEALTH_LOCK:
        _HEALTH_STORE[key] = entry
    return entry


def record_model_failure(
    cfg_or_id: Mapping[str, Any] | str | None,
    diagnostic: LlmDiagnostic,
    *,
    elapsed_ms: int | None = None,
    now: float | None = None,
) -> ModelHealthEntry | None:
    key = model_health_key(cfg_or_id)
    if not key:
        return None
    ts = time.monotonic() if now is None else float(now)
    name = str(cfg_or_id.get('name') or cfg_or_id.get('model') or '') if isinstance(cfg_or_id, Mapping) else ''
    mid = str(cfg_or_id.get('id') or '') if isinstance(cfg_or_id, Mapping) else key
    with _HEALTH_LOCK:
        prev = _HEALTH_STORE.get(key)
        failures = (prev.consecutive_failures + 1) if prev is not None else 1
        last_ok = prev.last_ok_at if prev is not None else None
        status = 'down' if diagnostic.is_outage else 'degraded'
        entry = ModelHealthEntry(
            model_key=key,
            model_id=mid,
            model_name=name or (prev.model_name if prev else ''),
            status=status,
            consecutive_failures=failures,
            last_error=diagnostic,
            last_checked_at=ts,
            last_ok_at=last_ok,
            elapsed_ms=elapsed_ms,
        )
        _HEALTH_STORE[key] = entry
    return entry


def get_model_health(
    cfg_or_id: Mapping[str, Any] | str | None,
    *,
    ttl_seconds: float = DEFAULT_OUTAGE_TTL_SECONDS,
    now: float | None = None,
) -> ModelHealthEntry | None:
    key = model_health_key(cfg_or_id)
    if not key:
        return None
    ts = time.monotonic() if now is None else float(now)
    with _HEALTH_LOCK:
        entry = _HEALTH_STORE.get(key)
    if entry is None:
        return None
    if entry.status != 'healthy' and ttl_seconds > 0 and (ts - entry.last_checked_at) > ttl_seconds:
        return None
    return entry


def clear_model_health(cfg_or_id: Mapping[str, Any] | str | None = None) -> None:
    with _HEALTH_LOCK:
        if cfg_or_id is None:
            _HEALTH_STORE.clear()
        else:
            key = model_health_key(cfg_or_id)
            _HEALTH_STORE.pop(key, None)


def list_healthy_fallbacks(
    current_cfg_or_id: Mapping[str, Any] | str | None,
    enabled_models: Iterable[Mapping[str, Any]],
    *,
    ttl_seconds: float = DEFAULT_OUTAGE_TTL_SECONDS,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """按健康度排序返回可切换的备用模型（已知健康 > 未知 > 非当前模型，排除活跃宕机模型）。"""
    cur_key = model_health_key(current_cfg_or_id)
    healthy: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    for raw in enabled_models or ():
        if not isinstance(raw, Mapping):
            continue
        key = model_health_key(raw)
        if not key or key == cur_key:
            continue
        item = dict(raw)
        entry = get_model_health(item, ttl_seconds=ttl_seconds, now=now)
        if entry is None:
            unknown.append(item)
        elif entry.status == 'healthy':
            healthy.append(item)
        elif entry.status == 'degraded':
            degraded.append(item)
        # status == 'down' 在 TTL 内跳过，不推荐给用户切过去再次撞墙
    return healthy + unknown + degraded


__all__ = [
    'DEFAULT_CONNECT_TIMEOUT_SECONDS',
    'DEFAULT_OUTAGE_TTL_SECONDS',
    'ERR_AUTH',
    'ERR_CONTEXT_OVERFLOW',
    'ERR_GATEWAY_DOWN',
    'ERR_INTERRUPTED',
    'ERR_MODEL_NOT_FOUND',
    'ERR_NO_MODEL',
    'ERR_RATE_LIMITED',
    'ERR_REQUEST_REJECTED',
    'ERR_TIMEOUT',
    'ERR_UNREACHABLE',
    'LlmDiagnostic',
    'ModelHealthEntry',
    'classify_llm_error',
    'clear_model_health',
    'get_model_health',
    'list_healthy_fallbacks',
    'model_health_key',
    'record_model_failure',
    'record_model_ok',
]
