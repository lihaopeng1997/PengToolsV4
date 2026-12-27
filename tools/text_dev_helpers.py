# -*- coding: utf-8 -*-
"""Java 开发常用文本转换（离线，不落盘）。"""

from __future__ import annotations

import base64
import datetime
import json
import re
from typing import Any
from urllib.parse import quote, unquote


class TextHelperError(ValueError):
    pass


def encode_base64(text: str) -> str:
    data = (text or '').encode('utf-8')
    return base64.b64encode(data).decode('ascii')


def decode_base64(text: str) -> str:
    raw = re.sub(r'\s+', '', text or '')
    if not raw:
        raise TextHelperError('Base64 输入为空')
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception as exc:
        raise TextHelperError(f'Base64 解码失败：{exc}') from exc
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise TextHelperError('解码结果不是合法 UTF-8 文本（不猜测二进制文件）') from exc


def encode_url(text: str) -> str:
    # 保留可读的 query 分隔符：对整串使用 quote，safe 保留 =&?/#:
    return quote(text or '', safe='=&?/#:/%')


def decode_url(text: str) -> str:
    try:
        return unquote(text or '')
    except Exception as exc:
        raise TextHelperError(f'URL 解码失败：{exc}') from exc


_UNICODE_ESCAPE_RE = re.compile(
    r'\\u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|\\u[0-9a-fA-F]{4}'
)


def encode_unicode_escapes(text: str) -> str:
    out = []
    for ch in text or '':
        code = ord(ch)
        if code > 0xffff:
            # JSON 的 ASCII 编码会将扩展平面字符写成一对 UTF-16 转义。
            out.append(json.dumps(ch, ensure_ascii=True)[1:-1])
        elif code > 127:
            out.append(f'\\u{code:04x}')
        else:
            out.append(ch)
    return ''.join(out)


def decode_unicode_escapes(text: str) -> str:
    def repl(match):
        escape = match.group()
        if len(escape) == 12:
            return json.loads('"' + escape + '"')
        code = int(escape[2:], 16)
        # 不完整的代理对保留原文，避免把孤立代理码写入 Qt 文本控件。
        return escape if 0xd800 <= code <= 0xdfff else chr(code)

    # 仅替换 \uXXXX；普通反斜杠保留
    return _UNICODE_ESCAPE_RE.sub(repl, text or '')


def parse_timestamp_input(text: str):
    """返回 (datetime_utc_naive_or_local, kind)。"""
    raw = (text or '').strip()
    if not raw:
        raise TextHelperError('时间输入为空')
    if re.fullmatch(r'\d{10}', raw):
        ts = int(raw)
        return datetime.datetime.fromtimestamp(ts), 'unix10'
    if re.fullmatch(r'\d{13}', raw):
        ts = int(raw) / 1000.0
        return datetime.datetime.fromtimestamp(ts), 'unix13'
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d %H:%M:%S', '%Y/%m/%d'):
        try:
            return datetime.datetime.strptime(raw, fmt), 'datetime'
        except ValueError:
            continue
    raise TextHelperError('无法识别时间：支持 10/13 位时间戳或 yyyy-MM-dd[ HH:mm:ss]')


def format_timestamp_bundle(text: str) -> str:
    dt, kind = parse_timestamp_input(text)
    # 本地时间视为系统时区；北京时间按 UTC+8 显示
    local = dt
    beijing = dt.astimezone(datetime.timezone(datetime.timedelta(hours=8))) if dt.tzinfo else (
        datetime.datetime.fromtimestamp(dt.timestamp(), tz=datetime.timezone(datetime.timedelta(hours=8)))
    )
    unix10 = int(local.timestamp())
    unix13 = int(local.timestamp() * 1000)
    return (
        f'输入类型：{kind}\n'
        f'Unix 秒（10 位）：{unix10}\n'
        f'Unix 毫秒（13 位）：{unix13}\n'
        f'本地时间：{local.strftime("%Y-%m-%d %H:%M:%S")}\n'
        f'北京时间（UTC+8）：{beijing.strftime("%Y-%m-%d %H:%M:%S %z")}'
    )


_EXCEPTION_LINE = re.compile(r'^([\w.$]+(?:Error|Exception|Throwable)(?:\$\w+)?):\s*(.*)$')
_CAUSED_BY = re.compile(r'^Caused by:\s*([\w.$]+)(?::\s*(.*))?$')
_AT_LINE = re.compile(r'^\s*at\s+([\w.$]+)\(([^)]*)\)$')


def extract_java_stack(text: str) -> dict:
    lines = (text or '').splitlines()
    first_exception = ''
    first_message = ''
    caused = []
    first_business = ''
    business_prefixes = ('com.', 'cn.', 'org.springframework', 'org.apache')
    skip_prefixes = ('java.', 'javax.', 'jdk.', 'sun.', 'com.sun.', 'kotlin.', 'scala.')

    for line in lines:
        m = _EXCEPTION_LINE.match(line.strip())
        if m and not first_exception:
            first_exception = m.group(1)
            first_message = m.group(2) or ''
            break
    for line in lines:
        m = _CAUSED_BY.match(line.strip())
        if m:
            caused.append((m.group(1), m.group(2) or ''))
    for line in lines:
        m = _AT_LINE.match(line)
        if not m:
            continue
        method = m.group(1)
        loc = m.group(2)
        if any(method.startswith(p) for p in skip_prefixes):
            continue
        if any(method.startswith(p) for p in business_prefixes) or not method.startswith('java'):
            first_business = f'at {method}({loc})'
            break

    chain = []
    if first_exception:
        chain.append(f'{first_exception}: {first_message}'.rstrip(': '))
    for name, msg in caused:
        chain.append(f'Caused by: {name}' + (f': {msg}' if msg else ''))
    summary = '异常链：\n' + ('\n'.join(chain) if chain else '（未识别到异常类）')
    summary += '\n\n首个业务位置：\n' + (first_business or '（未找到业务包 at 行）')
    compact = summary + '\n\n—— 原始堆栈 ——\n' + (text or '').strip()
    return {
        'first_exception': first_exception,
        'first_message': first_message,
        'caused_by': caused,
        'first_business_at': first_business,
        'compact_text': compact,
        'summary': summary,
    }


CLIPBOARD_SCAN_MAX_CHARS = 65536

_PREPARING_RE = re.compile(r'(?:==>\s*)?Preparing:\s*(.+)$', re.IGNORECASE)
_PARAMETERS_RE = re.compile(r'(?:==>\s*)?Parameters:\s*(.*)$', re.IGNORECASE)
_MYBATIS_PARAM_TOKEN_RE = re.compile(
    r'(?:^|,\s*)(?:(null)(?=\s*(?:,|$))|([\s\S]*?)\(([A-Za-z_$][A-Za-z0-9_$\[\]]*)\)(?=\s*(?:,|$)))'
)
_NUMERIC_TYPES = frozenset({
    'integer', 'int', 'long', 'short', 'byte', 'bigdecimal', 'biginteger',
    'double', 'float', 'number', 'decimal', 'atomicinteger', 'atomiclong',
})
_TIMESTAMP_TYPES = frozenset({
    'timestamp', 'localdatetime', 'offsetdatetime', 'zoneddatetime', 'datetime',
})
_DATE_TYPES = frozenset({'date', 'localdate', 'sqldate'})
_TIME_TYPES = frozenset({'time', 'localtime', 'sqltime'})
_NUMERIC_LITERAL_RE = re.compile(r'^[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$')


def _parse_mybatis_parameters(raw_params: str) -> list[tuple[str | None, str]]:
    """Parse MyBatis Parameters line into (value, type_name) tuples, preserving commas inside Strings."""
    text = (raw_params or '').strip()
    if not text:
        return []
    out: list[tuple[str | None, str]] = []
    pos = 0
    for match in _MYBATIS_PARAM_TOKEN_RE.finditer(text):
        if match.group(1) is not None:
            out.append((None, 'null'))
        else:
            out.append((match.group(2), match.group(3)))
        pos = match.end()
    # 兜底：若存在无类型括号的非标准参数片段
    if not out and text:
        for part in text.split(','):
            tok = part.strip()
            if tok.lower() == 'null':
                out.append((None, 'null'))
            else:
                out.append((tok, 'String'))
    elif pos < len(text) and text[pos:].strip(' ,'):
        tail = text[pos:].strip(' ,')
        if tail.lower() == 'null':
            out.append((None, 'null'))
        else:
            out.append((tail, 'String'))
    return out


def _format_mybatis_literal(value: str | None, type_name: str, dialect: str) -> str:
    if value is None or str(type_name or '').lower() == 'null':
        return 'NULL'
    t = str(type_name or 'String').strip().lower()
    d = str(dialect or 'oracle').strip().lower()
    is_oracle = d in ('oracle', 'oceanbase_oracle', 'dm', 'dameng')
    raw = str(value)
    escaped = raw.replace("'", "''")

    if t in _NUMERIC_TYPES and _NUMERIC_LITERAL_RE.fullmatch(raw.strip()):
        return raw.strip()
    if t in ('boolean', 'bool'):
        truthy = raw.strip().lower() in ('true', '1', 'yes', 'y')
        if is_oracle:
            return '1' if truthy else '0'
        return 'TRUE' if truthy else 'FALSE'
    if t in _TIMESTAMP_TYPES:
        norm = raw.strip().replace('T', ' ')
        # 去掉尾部时区如 +08:00 / Z 以便标准 TO_TIMESTAMP 识别
        norm_clean = re.sub(r'(?:Z|[+-]\d{2}:?\d{2})$', '', norm).strip()
        esc_dt = norm_clean.replace("'", "''")
        if is_oracle:
            if '.' in norm_clean:
                return f"TO_TIMESTAMP('{esc_dt}', 'YYYY-MM-DD HH24:MI:SS.FF')"
            return f"TO_DATE('{esc_dt}', 'YYYY-MM-DD HH24:MI:SS')"
        return f"'{esc_dt}'"
    if t in _DATE_TYPES:
        norm = raw.strip().replace('T', ' ')
        esc_d = norm.replace("'", "''")
        if is_oracle:
            if re.search(r'\d{2}:\d{2}:\d{2}', norm):
                return f"TO_DATE('{esc_d[:19]}', 'YYYY-MM-DD HH24:MI:SS')"
            return f"TO_DATE('{esc_d[:10]}', 'YYYY-MM-DD')"
        return f"'{esc_d}'"
    if t in _TIME_TYPES:
        return f"'{escaped.strip()}'"
    return f"'{escaped}'"


def _replace_sql_placeholders(sql_template: str, literals: list[str]) -> str:
    """Replace `?` bind placeholders outside quotes and SQL comments."""
    out: list[str] = []
    idx = 0
    param_i = 0
    n = len(sql_template)
    state = 'normal'
    while idx < n:
        ch = sql_template[idx]
        nxt = sql_template[idx + 1] if idx + 1 < n else ''
        if state == 'squote':
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append(nxt)
                idx += 2
                continue
            if ch == "'":
                state = 'normal'
            idx += 1
            continue
        if state == 'dquote':
            out.append(ch)
            if ch == '"':
                state = 'normal'
            idx += 1
            continue
        if state == 'line_comment':
            out.append(ch)
            if ch == '\n':
                state = 'normal'
            idx += 1
            continue
        if state == 'block_comment':
            out.append(ch)
            if ch == '*' and nxt == '/':
                out.append(nxt)
                idx += 2
                state = 'normal'
                continue
            idx += 1
            continue

        if ch == "'":
            state = 'squote'
            out.append(ch)
            idx += 1
            continue
        if ch == '"':
            state = 'dquote'
            out.append(ch)
            idx += 1
            continue
        if ch == '-' and nxt == '-':
            state = 'line_comment'
            out.append(ch)
            out.append(nxt)
            idx += 2
            continue
        if ch == '/' and nxt == '*':
            state = 'block_comment'
            out.append(ch)
            out.append(nxt)
            idx += 2
            continue
        if ch == '?' and param_i < len(literals):
            out.append(literals[param_i])
            param_i += 1
            idx += 1
            continue
        out.append(ch)
        idx += 1
    rendered = ''.join(out).strip()
    if rendered and not rendered.endswith(';'):
        rendered += ';'
    return rendered


def stitch_mybatis_sql(raw_log: str, dialect: str = 'oracle') -> list[str]:
    """Offline MyBatis Preparing + Parameters SQL stitcher (supports multi-statement logs)."""
    lines = str(raw_log or '').splitlines()
    pending_sql: str | None = None
    results: list[str] = []

    for line in lines:
        prep = _PREPARING_RE.search(line)
        if prep:
            if pending_sql is not None:
                results.append(_replace_sql_placeholders(pending_sql, []))
            pending_sql = prep.group(1).strip()
            continue
        if pending_sql is not None:
            pm = _PARAMETERS_RE.search(line)
            if pm:
                parsed_params = _parse_mybatis_parameters(pm.group(1))
                literals = [
                    _format_mybatis_literal(val, tname, dialect)
                    for val, tname in parsed_params
                ]
                results.append(_replace_sql_placeholders(pending_sql, literals))
                pending_sql = None

    if pending_sql is not None:
        results.append(_replace_sql_placeholders(pending_sql, []))

    if not results:
        raise TextHelperError('未识别到 MyBatis 日志（需包含 Preparing: 行，通常成对包含 Parameters: 行）')
    return results


def _try_unescape_or_parse_json(sample: str) -> Any | None:
    s = sample.strip()
    if len(s) < 12:
        return None
    # Case 1: 转义 JSON 字符串如 "{\"code\":200,...}" 或 {\"code\":200}
    if (s.startswith('"{') and s.endswith('}"')) or (s.startswith('"[') and s.endswith(']"')):
        try:
            inner = json.loads(s)
            if isinstance(inner, str) and inner.strip()[:1] in ('{', '['):
                return json.loads(inner)
        except Exception:
            pass
    if '\\"' in s and (s.startswith('{\\"') or s.startswith('[\\"')):
        try:
            unescaped = s.replace('\\"', '"').replace('\\\\', '\\')
            return json.loads(unescaped)
        except Exception:
            pass
    # Case 2: 单行压缩 JSON（多字段且未换行缩进）
    if s[0] in '{[' and s[-1] in '}]' and '\n' not in s and len(s) >= 24:
        try:
            parsed = json.loads(s)
            if isinstance(parsed, (dict, list)) and len(parsed) >= 1:
                return parsed
        except Exception:
            return None
    return None


def detect_clipboard_intent(text: str) -> dict[str, Any] | None:
    """Fast heuristic inspection of clipboard text (strictly capped at first 64KB)."""
    if not text:
        return None
    raw = str(text)
    truncated = len(raw) > CLIPBOARD_SCAN_MAX_CHARS
    sample = raw[:CLIPBOARD_SCAN_MAX_CHARS].strip()
    if not sample:
        return None

    # 1. MyBatis Preparing / Parameters 日志
    if re.search(r'Preparing:\s*\S+', sample, re.IGNORECASE) and re.search(r'Parameters:', sample, re.IGNORECASE):
        return {
            'kind': 'mybatis_log',
            'label_zh': '检测到 MyBatis SQL 日志',
            'label_en': 'MyBatis SQL Log detected',
            'action_zh': '拼成 SQL 并复制',
            'action_en': 'Stitch SQL & Copy',
            'target_tab': 'mybatis',
        }

    # 2. Java 异常堆栈
    if (
        ('Exception' in sample or 'Error:' in sample or 'Throwable' in sample)
        and re.search(r'^\s*at\s+[\w.$]+\([^)]+\)', sample, re.MULTILINE)
    ):
        info = extract_java_stack(sample)
        loc = info.get('first_business_at') or info.get('first_exception') or ''
        short = (loc[:34] + '…') if len(loc) > 35 else loc
        return {
            'kind': 'java_stack',
            'label_zh': f'Java 堆栈 · {short}' if short else '检测到 Java 异常堆栈',
            'label_en': 'Java Stack Trace detected',
            'action_zh': '提取业务首帧',
            'action_en': 'Extract Frame',
            'target_tab': 'java_stack',
        }

    # 3. 10/13 位 Unix 时间戳（仅完整短文本，零误报）
    if not truncated and re.fullmatch(r'(?:1[5-9]\d{8}|2[0-4]\d{8})(?:\d{3})?', sample):
        try:
            dt, _kind = parse_timestamp_input(sample)
            formatted = dt.strftime('%Y-%m-%d %H:%M:%S')
            return {
                'kind': 'unix_timestamp',
                'label_zh': f'时间戳 → {formatted}',
                'label_en': f'Timestamp → {formatted}',
                'action_zh': '复制时间',
                'action_en': 'Copy Time',
                'target_tab': 'timestamp',
                'preview': formatted,
            }
        except Exception:
            pass

    # 4. 压缩 / 转义 JSON（仅未超 64KB 时做完整解析，防止截断假阳性）
    if not truncated:
        parsed_json = _try_unescape_or_parse_json(sample)
        if parsed_json is not None:
            return {
                'kind': 'json',
                'label_zh': '检测到单行/转义 JSON',
                'label_en': 'Compact/Escaped JSON',
                'action_zh': '展开并复制',
                'action_en': 'Prettify & Copy',
                'target_tab': 'json',
            }

    # 5. URL 编码串（含至少 2 处 %XX 且无多行杂文）
    if not truncated and '\n' not in sample and len(sample) <= 4096:
        pct_hits = re.findall(r'%[0-9A-Fa-f]{2}', sample)
        if len(pct_hits) >= 3:
            return {
                'kind': 'url_encoded',
                'label_zh': '检测到 URL 编码参数',
                'label_en': 'URL-encoded text',
                'action_zh': '解码并复制',
                'action_en': 'Decode & Copy',
                'target_tab': 'url',
            }

    return None


def apply_clipboard_intent(text: str, kind: str, *, dialect: str = 'oracle') -> str:
    """Execute 1-click offline conversion for a detected clipboard intent."""
    raw = str(text or '')
    sample = raw[:CLIPBOARD_SCAN_MAX_CHARS]
    if kind == 'mybatis_log':
        stmts = stitch_mybatis_sql(sample, dialect=dialect)
        try:
            from tools.sql_tool import format_sql
            return '\n\n'.join(format_sql(s) for s in stmts)
        except Exception:
            return '\n\n'.join(stmts)
    if kind == 'java_stack':
        info = extract_java_stack(sample)
        return str(info.get('summary') or info.get('compact_text') or '')
    if kind == 'unix_timestamp':
        dt, _ = parse_timestamp_input(sample.strip())
        return dt.strftime('%Y-%m-%d %H:%M:%S')
    if kind == 'json':
        parsed = _try_unescape_or_parse_json(sample)
        if parsed is not None:
            return json.dumps(parsed, ensure_ascii=False, indent=2)
        obj = json.loads(sample.strip())
        return json.dumps(obj, ensure_ascii=False, indent=2)
    if kind == 'url_encoded':
        return decode_url(sample.strip())
    raise TextHelperError(f'不支持的剪贴板快捷转换类型：{kind}')
