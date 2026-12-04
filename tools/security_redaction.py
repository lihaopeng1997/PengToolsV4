# -*- coding: utf-8 -*-
"""Shared field-name sensitivity checks for transport scrubbing and result projection.

Lives in top-level ``tools/`` so ``intranet_llm`` and ``data_center`` both depend
downward on one authority instead of cross-importing private domain helpers.
"""
from __future__ import annotations

import re
from typing import Any

SENSITIVE_FIELD_NAMES = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "token",
        "secret",
        "authorization",
        "cookie",
        "apikey",
        "api_key",
        "access_token",
        "refresh_token",
        "client_secret",
        "private_key",
        "credential",
        "credentials",
        "jwt",
    }
)

_SENSITIVE_PART = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|token|secret|authorization|cookie|api_key|apikey|"
    r"access_token|refresh_token|client_secret|app_secret|private_key|credential|"
    r"credentials|jwt|passphrase|auth_key|secret_key)(?:_|$)"
)
_SENSITIVE_CJK = re.compile(r"(?:密码|口令|密钥|秘钥|令牌|凭证|凭据|私钥|鉴权|授权码)")
_CAMEL_SPLIT_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_SPLIT_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")


def normalize_field_name(value: Any) -> str:
    raw = str(value or "")
    raw = _CAMEL_SPLIT_2.sub(r"\1_\2", raw)
    raw = _CAMEL_SPLIT_1.sub(r"\1_\2", raw)
    return re.sub(r"[^a-z0-9]+", "_", raw.casefold()).strip("_")


def is_sensitive_name(name: Any, extra: frozenset[str] = frozenset()) -> bool:
    raw = str(name or "")
    if _SENSITIVE_CJK.search(raw):
        return True
    normalized = normalize_field_name(raw)
    return (
        normalized in SENSITIVE_FIELD_NAMES
        or normalized in extra
        or bool(_SENSITIVE_PART.search(normalized))
    )


_REDACT_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+\S+", re.IGNORECASE)
_REDACT_URL_AUTH_RE = re.compile(r"(?<![A-Za-z0-9+.-])([a-z][a-z0-9+.-]{0,15}://)([^/@\s]{1,128}):([^@\s]{1,256})@", re.IGNORECASE)
_REDACT_ORACLE_AUTH_RE = re.compile(r"(jdbc:oracle:thin:)([^/\s@]{1,128})/([^@\s]{1,256})@", re.IGNORECASE)
_REDACT_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]{0,32}PRIVATE KEY-----",
)
_REDACT_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:sk-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|glpat-[A-Za-z0-9_\-]{12,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,})(?![A-Za-z0-9_])"
)
_SENSITIVE_KEY_ALT = (
    r"(?:password|passwd|pwd|passphrase|token|secret|authorization|cookie|api[_-]?key|"
    r"access[_-]?key|secret[_-]?key|private[_-]?key|client[_-]?secret|app[_-]?secret|"
    r"auth[_-]?key|credential|jwt|密码|口令|密钥|秘钥|令牌|凭证|凭据)"
)
_REDACT_JSON_KV_RE = re.compile(
    r'(["\'])([A-Za-z0-9_.\-]{0,32}' + _SENSITIVE_KEY_ALT + r'[A-Za-z0-9_.\-]{0,16})\1\s*[:=：]\s*(?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s,;\}\]]+)',
    re.IGNORECASE,
)
_REDACT_KV_RE = re.compile(
    r'(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{0,32}' + _SENSITIVE_KEY_ALT + r'[A-Za-z0-9_.\-]{0,16})\s*[=:：]\s*(?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s,;\}\]]+)',
    re.IGNORECASE,
)


def redact_sensitive_text(text: Any) -> str:
    """Mask tokens, passwords, PEM keys, JDBC credentials, and URL auth in text sent to models/logs."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    low = cleaned.lower()
    if "-----begin " in low and "private key-----" in low:
        cleaned = _REDACT_PEM_BLOCK_RE.sub("[PRIVATE_KEY_REDACTED]", cleaned)
    if "bearer " in low or "basic " in low:
        cleaned = _REDACT_BEARER_RE.sub(lambda m: f"{m.group(1)} ***", cleaned)
    if "://" in cleaned and "@" in cleaned:
        cleaned = _REDACT_URL_AUTH_RE.sub(r"\1***:***@", cleaned)
    if "jdbc:oracle:thin:" in low:
        cleaned = _REDACT_ORACLE_AUTH_RE.sub(r"\1\2/***@", cleaned)
    if any(tok in cleaned for tok in ("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "glpat-", "AKIA", "xox")):
        cleaned = _REDACT_TOKEN_PREFIX_RE.sub("***", cleaned)
    if any(ch in cleaned for ch in ("=", ":", "：")):
        cleaned = _REDACT_JSON_KV_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}{m.group(1)}: "***"', cleaned)
        cleaned = _REDACT_KV_RE.sub(lambda m: f"{m.group(1)}=***", cleaned)
    return cleaned


_BENIGN_SOURCE_KEYS = frozenset({
    "cancellation_token",
    "cancel_token",
    "max_tokens",
    "max_output_tokens",
    "max_input_tokens",
    "prompt_tokens",
    "input_tokens",
    "output_tokens",
    "completion_tokens",
    "total_tokens",
    "token_count",
    "token_budget",
    "token_limit",
    "token_estimator",
    "tokenizer",
    "next_token",
    "page_token",
    "tokens",
})
_REDACT_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}(?![A-Za-z0-9_\-])"
)
_SRC_QUOTED_KV_RE = re.compile(
    r'(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{0,32}' + _SENSITIVE_KEY_ALT + r'[A-Za-z0-9_.\-]{0,16})(\s*[=:：]\s*)(["\'])((?:[^"\'\\\r\n]|\\.)+)\3',
    re.IGNORECASE,
)
_SRC_JSON_QUOTED_KV_RE = re.compile(
    r'(["\'])([A-Za-z0-9_.\-]{0,32}' + _SENSITIVE_KEY_ALT + r'[A-Za-z0-9_.\-]{0,16})\1(\s*[:=：]\s*)(["\'])((?:[^"\'\\\r\n]|\\.)+)\4',
    re.IGNORECASE,
)
_SRC_BARE_CONFIG_KV_RE = re.compile(
    r'(?m)^([ \t]*[A-Za-z0-9_.\-]{0,32}' + _SENSITIVE_KEY_ALT + r'[A-Za-z0-9_.\-]{0,16})([=:：][ \t]*)([^\s"\'#,;{}\[\]()]+)',
    re.IGNORECASE,
)
_BARE_NON_SECRET_LITERALS = frozenset({"true", "false", "none", "null", "nil", "nan", "undefined", "***"})


def _is_benign_source_key(key: str) -> bool:
    norm = normalize_field_name(key)
    return norm in _BENIGN_SOURCE_KEYS


def _is_template_placeholder(val: str) -> bool:
    s = val.strip()
    if not s or s == "***":
        return True
    if (s.startswith("${") and s.endswith("}")) or (s.startswith("{{") and s.endswith("}}")):
        return True
    return False


def redact_source_code_secrets(text: Any) -> str:
    """Scrub hardcoded secrets from source/config text sent to models while preserving code expressions.

    Preserves legitimate code statements like ``cancellation_token = CancellationToken()``,
    ``max_tokens = 8192``, and ``user_password = request.get('pwd')`` so the Agent can read
    and edit code accurately, while masking PEM keys, Bearer/Basic headers, URL/JDBC auth,
    high-signal API tokens/JWTs, hardcoded quoted secret literals, and bare config secrets.
    """
    cleaned = str(text or "")
    if not cleaned:
        return ""
    low = cleaned.lower()
    if "-----begin " in low and "private key-----" in low:
        cleaned = _REDACT_PEM_BLOCK_RE.sub("[PRIVATE_KEY_REDACTED]", cleaned)
    if "bearer " in low or "basic " in low:
        cleaned = _REDACT_BEARER_RE.sub(lambda m: f"{m.group(1)} ***", cleaned)
    if "://" in cleaned and "@" in cleaned:
        cleaned = _REDACT_URL_AUTH_RE.sub(r"\1***:***@", cleaned)
    if "jdbc:oracle:thin:" in low:
        cleaned = _REDACT_ORACLE_AUTH_RE.sub(r"\1\2/***@", cleaned)
    if "eyj" in low and "." in cleaned:
        cleaned = _REDACT_JWT_RE.sub("***", cleaned)
    if any(tok in cleaned for tok in ("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "glpat-", "AKIA", "xox")):
        cleaned = _REDACT_TOKEN_PREFIX_RE.sub("***", cleaned)
    if any(ch in cleaned for ch in ("=", ":", "：")):
        def _rep_json(m: re.Match[str]) -> str:
            key = m.group(2)
            val = m.group(5)
            if _is_benign_source_key(key) or _is_template_placeholder(val):
                return m.group(0)
            return f"{m.group(1)}{key}{m.group(1)}{m.group(3)}{m.group(4)}***{m.group(4)}"

        def _rep_quoted(m: re.Match[str]) -> str:
            key = m.group(1)
            val = m.group(4)
            if _is_benign_source_key(key) or _is_template_placeholder(val):
                return m.group(0)
            return f"{key}{m.group(2)}{m.group(3)}***{m.group(3)}"

        def _rep_bare(m: re.Match[str]) -> str:
            key = m.group(1).strip()
            sep = m.group(2)
            val = m.group(3)
            if _is_benign_source_key(key):
                return m.group(0)
            if val.lower() in _BARE_NON_SECRET_LITERALS or val.isdigit() or _is_template_placeholder(val):
                return m.group(0)
            if "." in val and not any(ch in val for ch in ("@", "/", "!", "$", "%")):
                return m.group(0)
            return f"{m.group(1)}{sep}***"

        cleaned = _SRC_JSON_QUOTED_KV_RE.sub(_rep_json, cleaned)
        cleaned = _SRC_QUOTED_KV_RE.sub(_rep_quoted, cleaned)
        cleaned = _SRC_BARE_CONFIG_KV_RE.sub(_rep_bare, cleaned)
    return cleaned


def redact_source_code_value(value: Any) -> Any:
    """Recursively scrub hardcoded secrets from source-tool payloads (read_file/search_code)."""
    if isinstance(value, str):
        return redact_source_code_secrets(value)
    if isinstance(value, list):
        return [redact_source_code_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_source_code_value(item) for item in value]
    if isinstance(value, dict):
        return {k: redact_source_code_value(v) for k, v in value.items()}
    return value


def redact_sensitive_value(value: Any, *, key_hint: str = "") -> Any:
    """Recursively scrub secrets from structured payloads before crossing the model boundary."""
    if isinstance(value, str):
        if key_hint and is_sensitive_name(key_hint) and value.strip():
            return "***"
        return redact_sensitive_text(value)
    if isinstance(value, list):
        return [redact_sensitive_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive_value(item) for item in value]
    if isinstance(value, dict):
        return {k: redact_sensitive_value(v, key_hint=str(k)) for k, v in value.items()}
    return value
