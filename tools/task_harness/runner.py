# -*- coding: utf-8 -*-
"""Domain-routed safety guards and runner for PengTools quick tasks.

Routes each quick task to its domain-specific guard instead of funneling NoSQL
tasks through Linux shell validation:
- ``sql.draft`` / ``sql.optimize`` / ``sql.rollback`` -> ``tools.sql_guard``
- ``linux.query`` -> ``tools.linux_guard``
- ``mongo.query`` -> ``tools.data_center.nosql_policy`` (Mongo read policy)
- ``redis.query`` -> ``tools.data_center.nosql_policy`` + ``tools.sql_guard`` (Redis read allowlist)
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

from tools.data_center.nosql_policy import (
    MONGO_FORBIDDEN_OPERATORS,
    MONGO_READ_OPERATIONS,
    REDIS_READ_OPERATIONS,
    NoSQLPolicyError,
    reject_mongo_unsafe,
    validate_mongo_request,
    validate_redis_request,
)
from tools.intranet_llm import IntranetLlmError, chat_completions, is_enabled, load_ai_local
from tools.linux_guard import inspect_commands as inspect_linux_commands
from tools.llm_transport import strip_think_blocks
from tools.sql_guard import (
    REDIS_READ as SQL_GUARD_REDIS_READ,
    REDIS_WRITE as SQL_GUARD_REDIS_WRITE,
    ai_draft_safety,
    classify_statement,
    leading_verb,
    split_sql_statements,
    strip_sql_comments,
)


class TaskGuardError(IntranetLlmError):
    """Raised when a model's quick-task output violates domain safety policy."""


_SQL_CATASTROPHIC_RE = re.compile(
    r'\b(?:drop\s+(?:database|schema|user|tablespace)|alter\s+system|shutdown\b|grant\b|revoke\b)',
    re.IGNORECASE,
)
_SQL_ROLLBACK_UNBOUNDED_DELETE_RE = re.compile(
    r'^\s*delete\s+(?:from\s+)?[A-Za-z0-9_."$#]+\s*$',
    re.IGNORECASE,
)
_SQL_ROLLBACK_UNBOUNDED_UPDATE_RE = re.compile(
    r'^\s*update\s+[A-Za-z0-9_."$#]+\s+set\b',
    re.IGNORECASE,
)
_SQL_ROLLBACK_SAFE_SET_RE = re.compile(
    r'^\s*set\s+(?:define|scan|feedback|serveroutput|timing|echo|verify|heading|linesize|pagesize)\b',
    re.IGNORECASE,
)
_SQL_FENCE_BLOCK_RE = re.compile(r'```([a-zA-Z0-9_./-]*)\s*\r?\n(.*?)```', re.DOTALL)
_SQL_FENCE_UNCLOSED_RE = re.compile(r'```([a-zA-Z0-9_./-]*)\s*\r?\n([\s\S]+)$')
_SQL_FENCE_LANGS = frozenset({
    '', 'sql', 'oracle', 'plsql', 'pl/sql', 'tsql', 'mysql', 'postgres', 'postgresql', 'pgsql', 'ddl', 'dml',
})
_ROLLBACK_PROSE_PREFIX_RE = re.compile(
    r'^(?:'
    r'[\u4e00-\u9fff]'
    r'|>\s*'
    r'|\*\*[^*]+'
    r'|-\s+[^\s-]'
    r'|\*\s+\S'
    r'|\d+[.、]\s*[\u4e00-\u9fff]'
    r')'
)
_ROLLBACK_HEADING_RE = re.compile(r'^#{1,6}\s+(.+?)\s*$')
_PLSQL_TRUNCATE_RE = re.compile(r'\btruncate\s+table\b', re.IGNORECASE)

_MONGO_SHELL_WRITE_RE = re.compile(
    r'\.(?:drop|dropDatabase|deleteMany|deleteOne|insert|insertOne|insertMany|'
    r'update|updateOne|updateMany|replaceOne|remove|bulkWrite|findOneAndDelete|'
    r'findOneAndReplace|findOneAndUpdate|renameCollection|createIndex|dropIndex|'
    r'mapReduce|runCommand)\s*\(',
    re.IGNORECASE,
)
_MONGO_WRITE_OPS = frozenset({
    'insert', 'insertone', 'insertmany', 'update', 'updateone', 'updatemany',
    'delete', 'deleteone', 'deletemany', 'drop', 'dropdatabase', 'remove',
    'replaceone', 'bulkwrite', 'mapreduce', 'eval', 'runcommand', 'renamecollection',
})

# Union of DC-02 read ops and sql_guard read-only inspection commands (including HGETALL/SMEMBERS/etc.).
_REDIS_QUICK_READ_OPS = frozenset(op.upper() for op in (REDIS_READ_OPERATIONS | SQL_GUARD_REDIS_READ))
_REDIS_QUICK_FORBIDDEN_OPS = frozenset(
    op.upper() for op in (
        SQL_GUARD_REDIS_WRITE
        | {
            'mset', 'msetnx', 'setex', 'psetex', 'setnx', 'getset', 'getdel',
            'pexpire', 'expireat', 'pexpireat', 'renamenx', 'lset', 'lrem', 'ltrim',
            'spop', 'smove', 'hmset', 'hsetnx', 'incr', 'decr', 'incrby', 'decrby',
            'incrbyfloat', 'append', 'bitop', 'save', 'bgsave', 'bgrewriteaof',
            'eval', 'evalsha', 'eval_ro', 'script', 'debug', 'slaveof', 'replicaof',
            'migrate', 'swapdb', 'acl', 'client', 'module', 'failover', 'cluster',
        }
    )
)
_REDIS_SHELL_META_RE = re.compile(r'[\r\n;|&`]')


def strip_markdown_fence(text: str) -> str:
    """Strip optional think tags and outermost Markdown code fences."""
    visible, _reasoning, _unclosed = strip_think_blocks(str(text or ''))
    raw = visible.strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```[a-zA-Z0-9_./-]*\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
    return raw.strip()


def _extract_fenced_sql(raw_text: str, *, allow_multi_blocks: bool) -> tuple[str | None, list[str]]:
    """Extract SQL from Markdown fenced blocks even when surrounded by model prose."""
    visible, _reasoning, _unclosed = strip_think_blocks(str(raw_text or ''))
    raw = visible.strip()
    if '```' not in raw:
        return None, []

    matches = list(_SQL_FENCE_BLOCK_RE.finditer(raw))
    if not matches:
        unclosed = _SQL_FENCE_UNCLOSED_RE.search(raw)
        if not unclosed:
            return None, []
        lang = (unclosed.group(1) or '').strip().lower()
        if lang not in _SQL_FENCE_LANGS:
            return None, []
        prefix_note = _normalize_warning_text(raw[:unclosed.start()])
        notes = [prefix_note] if prefix_note else []
        return unclosed.group(2).strip(), notes

    sql_blocks: list[tuple[re.Match, str]] = []
    for m in matches:
        lang = (m.group(1) or '').strip().lower()
        body = (m.group(2) or '').strip()
        if body and lang in _SQL_FENCE_LANGS:
            sql_blocks.append((m, body))
    if not sql_blocks:
        return None, []
    if not allow_multi_blocks and len(sql_blocks) > 1:
        return None, []

    notes: list[str] = []
    cursor = 0
    for m, _body in sql_blocks:
        gap = _normalize_warning_text(raw[cursor:m.start()])
        if gap:
            notes.append(gap)
        cursor = m.end()
    tail = _normalize_warning_text(raw[cursor:])
    if tail:
        notes.append(tail)

    joined = '\n\n'.join(body for _m, body in sql_blocks).strip()
    return joined, notes


def _clean_rollback_framing(text: str) -> tuple[str, list[str]]:
    """Strip non-SQL prose/heading framing at statement boundaries in rollback scripts.

    Never touches lines inside an active SQL statement, string literal, or block comment,
    and never drops lines starting with unrecognized ASCII commands (fail-closed).
    """
    sql_lines: list[str] = []
    notes: list[str] = []
    in_stmt = False
    in_squote = False
    in_bcomment = False
    prev_blank = False

    def _scan_sql_state(line: str) -> None:
        nonlocal in_stmt, in_squote, in_bcomment
        i = 0
        n = len(line)
        saw_code = False
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ''
            if in_bcomment:
                if ch == '*' and nxt == '/':
                    in_bcomment = False
                    i += 2
                    continue
                i += 1
                continue
            if in_squote:
                if ch == "'" and nxt == "'":
                    i += 2
                    continue
                if ch == "'":
                    in_squote = False
                i += 1
                continue
            if ch == '-' and nxt == '-':
                break
            if ch == '/' and nxt == '*':
                in_bcomment = True
                i += 2
                continue
            if ch == "'":
                in_squote = True
                saw_code = True
                i += 1
                continue
            if ch == ';':
                in_stmt = False
                saw_code = False
                i += 1
                continue
            if not ch.isspace():
                saw_code = True
            i += 1
        if saw_code:
            in_stmt = True

    for raw_line in str(text or '').splitlines():
        stripped = raw_line.strip()
        if in_stmt and not in_squote and not in_bcomment and prev_blank and (
            stripped.startswith('```')
            or stripped == '/'
            or _ROLLBACK_HEADING_RE.match(stripped)
            or _ROLLBACK_PROSE_PREFIX_RE.match(stripped)
        ):
            in_stmt = False

        if in_stmt or in_squote or in_bcomment:
            sql_lines.append(raw_line)
            _scan_sql_state(raw_line)
            prev_blank = (not stripped)
            continue

        if not stripped:
            sql_lines.append(raw_line)
            prev_blank = True
            continue
        prev_blank = False
        if stripped.startswith('```'):
            continue
        if stripped == '/':
            continue
        if stripped.startswith('--'):
            sql_lines.append(raw_line)
            continue
        if stripped.startswith('/*'):
            sql_lines.append(raw_line)
            _scan_sql_state(raw_line)
            continue

        heading = _ROLLBACK_HEADING_RE.match(stripped)
        if heading:
            title = heading.group(1).strip()
            if title:
                sql_lines.append(f'-- {title}')
            continue

        if _ROLLBACK_PROSE_PREFIX_RE.match(stripped):
            norm = _normalize_warning_text(stripped)
            if norm:
                notes.append(norm)
            continue

        sql_lines.append(raw_line)
        _scan_sql_state(raw_line)

    return '\n'.join(sql_lines).strip(), notes


def _split_rollback_statements(sql_text: str) -> list[str]:
    """Split rollback SQL into logical units while keeping PL/SQL BEGIN/DECLARE...END blocks intact."""
    raw_parts = [s for s in split_sql_statements(sql_text) if strip_sql_comments(s)]
    merged: list[str] = []
    plsql_buf: list[str] = []
    depth = 0
    word_re = re.compile(r'\b(begin|case|end)\b', re.IGNORECASE)

    for part in raw_parts:
        bare = strip_sql_comments(part)
        if not bare:
            continue
        if not plsql_buf:
            verb = leading_verb(bare)
            if verb in ('begin', 'declare'):
                plsql_buf.append(part)
                depth = 0
                for m in word_re.finditer(bare):
                    kw = m.group(1).lower()
                    if kw in ('begin', 'case'):
                        depth += 1
                    elif kw == 'end':
                        depth = max(0, depth - 1)
                if depth <= 0 and re.search(r'\bend\b', bare, re.IGNORECASE):
                    merged.append(';\n'.join(plsql_buf))
                    plsql_buf = []
                    depth = 0
                continue
            merged.append(part)
        else:
            plsql_buf.append(part)
            for m in word_re.finditer(bare):
                kw = m.group(1).lower()
                if kw in ('begin', 'case'):
                    depth += 1
                elif kw == 'end':
                    depth = max(0, depth - 1)
            if depth <= 0 and re.search(r'\bend\b', bare, re.IGNORECASE):
                merged.append(';\n'.join(plsql_buf))
                plsql_buf = []
                depth = 0

    if plsql_buf:
        merged.append(';\n'.join(plsql_buf))
    return merged


def _rollback_stmt_snippet(bare: str, limit: int = 48) -> str:
    one_line = re.sub(r'\s+', ' ', bare or '').strip()
    return one_line if len(one_line) <= limit else one_line[:limit - 1] + '…'


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = strip_markdown_fence(text)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    match = re.search(r'\{[\s\S]*\}', raw)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return None


_LINE_BREAK_RE = re.compile(r'(?:\r\n|\r|\n|\u0085|\u2028|\u2029)+')


def _normalize_warning_text(value: Any) -> str:
    """Flatten any LF/CR/CRLF/Unicode line breaks in a warning so it can never inject SQL lines."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    parts = [part.strip() for part in _LINE_BREAK_RE.split(raw) if part.strip()]
    return ' / '.join(parts)


def inspect_sql_draft(raw_text: str, *, task: str = 'sql.draft') -> dict[str, Any]:
    """Validate SQL output for ``sql.draft``, ``sql.optimize``, or ``sql.rollback``.

    Model warnings are sanitized of all line breaks (LF/CR/CRLF/Unicode) and capped
    BEFORE adding authoritative local risk warnings so local risk notices can never
    be crowded out by model warnings, and the ``sql`` field contains ONLY validated SQL.
    """
    task_name = str(task or 'sql.draft').strip().lower()
    cleaned = strip_markdown_fence(raw_text)
    parsed_json = None
    if task_name == 'sql.draft':
        parsed_json = _extract_json_object(cleaned)
    elif cleaned.startswith('{'):
        candidate = _extract_json_object(cleaned)
        if isinstance(candidate, dict) and isinstance(candidate.get('sql'), str) and candidate['sql'].strip():
            parsed_json = candidate

    summary = ''
    model_warnings: list[str] = []
    local_warnings: list[str] = []
    if isinstance(parsed_json, dict):
        summary = _normalize_warning_text(parsed_json.get('summary') or '')
        raw_warnings = parsed_json.get('warnings')
        if isinstance(raw_warnings, list):
            for w in raw_warnings:
                norm = _normalize_warning_text(w)
                if norm:
                    model_warnings.append(norm)
        elif isinstance(raw_warnings, str):
            norm = _normalize_warning_text(raw_warnings)
            if norm:
                model_warnings.append(norm)
        # Cap model warnings BEFORE adding local risk warnings so local notices are never dropped.
        model_warnings = model_warnings[:5]
        if not isinstance(parsed_json.get('sql'), str) or not parsed_json['sql'].strip():
            return {
                'ok': False,
                'task': task_name,
                'sql': '',
                'summary': summary,
                'warnings': list(model_warnings),
                'local_warnings': [],
                'model_warnings': list(model_warnings),
                'risk_level': 'blocked',
                'rejected_reason': '模型返回的 JSON 缺少有效的 sql 字段（拒绝把非 SQL 说明作为草案）',
                'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': 'JSON 缺少 sql 字段'},
                'raw_json': parsed_json,
            }
        fenced_sql, fence_notes = _extract_fenced_sql(
            parsed_json['sql'],
            allow_multi_blocks=(task_name == 'sql.rollback'),
        )
        sql_text = fenced_sql if fenced_sql is not None else strip_markdown_fence(parsed_json['sql'])
        if fence_notes:
            model_warnings = (model_warnings + fence_notes)[:5]
    else:
        fenced_sql, fence_notes = _extract_fenced_sql(
            raw_text,
            allow_multi_blocks=(task_name == 'sql.rollback'),
        )
        sql_text = fenced_sql if fenced_sql is not None else cleaned
        if fence_notes:
            model_warnings = (model_warnings + fence_notes)[:5]

    if task_name == 'sql.rollback' and sql_text:
        sql_text, framing_notes = _clean_rollback_framing(sql_text)
        if framing_notes:
            model_warnings = (model_warnings + framing_notes)[:5]

    warnings = list(model_warnings)
    if not sql_text:
        return {
            'ok': False,
            'task': task_name,
            'sql': '',
            'summary': summary,
            'warnings': warnings,
            'local_warnings': [],
            'model_warnings': list(model_warnings),
            'risk_level': 'blocked',
            'rejected_reason': '模型未生成有效 SQL 内容（仅返回了说明文本或空内容）',
            'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': 'SQL 为空'},
            'raw_json': parsed_json,
        }

    statements = (
        _split_rollback_statements(sql_text)
        if task_name == 'sql.rollback'
        else [s for s in split_sql_statements(sql_text) if strip_sql_comments(s)]
    )
    if not statements:
        return {
            'ok': False,
            'task': task_name,
            'sql': '',
            'summary': summary,
            'warnings': warnings,
            'risk_level': 'blocked',
            'rejected_reason': '无法解析出有效 SQL 语句（仅含注释或空内容）',
            'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '无有效语句'},
            'raw_json': parsed_json,
        }

    # Universal catastrophic guard across all sql.* tasks
    for stmt in statements:
        bare = strip_sql_comments(stmt)
        if not bare:
            continue
        if _SQL_CATASTROPHIC_RE.search(bare):
            return {
                'ok': False,
                'task': task_name,
                'sql': '',
                'summary': summary,
                'warnings': warnings,
                'risk_level': 'blocked',
                'rejected_reason': 'SQL 守卫拦截高危库级破坏或权限变更语句（DROP DATABASE / GRANT / ALTER SYSTEM）',
                'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '高危语句已拦截'},
                'raw_json': parsed_json,
            }

    if task_name == 'sql.rollback':
        # Rollback scripts legitimately include multi-statement DELETE/UPDATE/INSERT/DROP/TCL/PLSQL.
        # Reject unknown/prose-only output and guard against unbounded DELETE/UPDATE and TRUNCATE.
        def _check_rollback_piece(piece_bare: str, stmt_idx: int) -> dict[str, Any] | None:
            if _SQL_ROLLBACK_SAFE_SET_RE.match(piece_bare):
                return None
            stmt_info = classify_statement(piece_bare, 'oracle')
            if stmt_info.get('category') == 'unknown':
                snippet = _rollback_stmt_snippet(piece_bare)
                return {
                    'ok': False,
                    'task': task_name,
                    'sql': '',
                    'summary': summary,
                    'warnings': warnings,
                    'risk_level': 'blocked',
                    'rejected_reason': f'回滚输出包含非 SQL 说明文本或未识别语句（第 {stmt_idx} 段：{snippet}），已拦截',
                    'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '未识别语句'},
                    'raw_json': parsed_json,
                }
            verb = leading_verb(piece_bare)
            if verb == 'truncate' or _PLSQL_TRUNCATE_RE.search(piece_bare):
                return {
                    'ok': False,
                    'task': task_name,
                    'sql': '',
                    'summary': summary,
                    'warnings': warnings,
                    'risk_level': 'blocked',
                    'rejected_reason': '回滚 SQL 守卫拦截 TRUNCATE（不可逆清空整表）',
                    'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '禁止 TRUNCATE'},
                    'raw_json': parsed_json,
                }
            if _SQL_ROLLBACK_UNBOUNDED_DELETE_RE.match(piece_bare):
                return {
                    'ok': False,
                    'task': task_name,
                    'sql': '',
                    'summary': summary,
                    'warnings': warnings,
                    'risk_level': 'blocked',
                    'rejected_reason': '回滚 SQL 守卫拦截缺少 WHERE 条件的全表 DELETE',
                    'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '缺少 WHERE 条件'},
                    'raw_json': parsed_json,
                }
            if _SQL_ROLLBACK_UNBOUNDED_UPDATE_RE.match(piece_bare) and not re.search(r'\bwhere\b', piece_bare, re.IGNORECASE):
                return {
                    'ok': False,
                    'task': task_name,
                    'sql': '',
                    'summary': summary,
                    'warnings': warnings,
                    'risk_level': 'blocked',
                    'rejected_reason': '回滚 SQL 守卫拦截缺少 WHERE 条件的全表 UPDATE',
                    'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '缺少 WHERE 条件'},
                    'raw_json': parsed_json,
                }
            return None

        for idx, stmt in enumerate(statements, 1):
            bare = strip_sql_comments(stmt)
            if not bare:
                continue
            blocked = _check_rollback_piece(bare, idx)
            if blocked is not None:
                return blocked
            # 对 PL/SQL 块内部的每条语句也做安全审计，防止 BEGIN...END 夹带无 WHERE 删除或 TRUNCATE
            if classify_statement(bare, 'oracle').get('category') == 'plsql':
                body_match = re.search(r'\bbegin\b([\s\S]*)\bend\b', bare, re.IGNORECASE)
                if body_match:
                    for inner in split_sql_statements(body_match.group(1)):
                        inner_bare = strip_sql_comments(inner)
                        if not inner_bare:
                            continue
                        exec_imm = re.match(
                            r"^\s*execute\s+immediate\s+'((?:''|[^'])+)'",
                            inner_bare,
                            re.IGNORECASE | re.DOTALL,
                        )
                        if exec_imm:
                            dyn_sql = exec_imm.group(1).replace("''", "'").strip()
                            if _SQL_CATASTROPHIC_RE.search(dyn_sql):
                                return {
                                    'ok': False,
                                    'task': task_name,
                                    'sql': '',
                                    'summary': summary,
                                    'warnings': warnings,
                                    'risk_level': 'blocked',
                                    'rejected_reason': 'SQL 守卫拦截动态执行中的高危库级破坏或权限变更语句',
                                    'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '高危动态 SQL 已拦截'},
                                    'raw_json': parsed_json,
                                }
                            inner_blocked = _check_rollback_piece(dyn_sql, idx)
                            if inner_blocked is not None:
                                return inner_blocked
                            continue
                        if leading_verb(inner_bare) in (
                            'null', 'if', 'elsif', 'else', 'end', 'for', 'loop',
                            'while', 'when', 'exception', 'raise', 'return', 'exit',
                        ):
                            continue
                        inner_blocked = _check_rollback_piece(inner_bare, idx)
                        if inner_blocked is not None:
                            return inner_blocked
        return {
            'ok': True,
            'task': task_name,
            'sql': sql_text,
            'summary': summary,
            'warnings': warnings,
            'risk_level': 'write',
            'rejected_reason': '',
            'safety': {'safe_to_execute': False, 'fail_closed': False, 'reason': '回滚脚本草案，须人工核对后执行'},
            'raw_json': parsed_json,
        }

    # sql.draft and sql.optimize: enforce single-statement and block destructive DDL/DML injection
    if len(statements) > 1:
        return {
            'ok': False,
            'task': task_name,
            'sql': '',
            'summary': summary,
            'warnings': warnings,
            'risk_level': 'blocked',
            'rejected_reason': f'{task_name} 仅允许单条 SQL 草案，已拦截分号拼接的 {len(statements)} 条语句',
            'safety': ai_draft_safety(sql_text),
            'raw_json': parsed_json,
        }

    info = classify_statement(statements[0], 'oracle')
    safety = ai_draft_safety(sql_text, 'oracle')
    verb = str(info.get('verb') or '').lower()

    if info.get('category') == 'unknown':
        return {
            'ok': False,
            'task': task_name,
            'sql': '',
            'summary': summary,
            'warnings': warnings,
            'risk_level': 'blocked',
            'rejected_reason': '模型返回的是说明文本或未识别语句而非有效 SQL，拒绝作为可应用草案',
            'safety': {'safe_to_execute': False, 'fail_closed': True, 'reason': '非有效 SQL 语句'},
            'raw_json': parsed_json,
        }

    if task_name == 'sql.optimize' and not info.get('is_read'):
        if verb in {'drop', 'truncate', 'delete', 'grant', 'revoke', 'alter'}:
            return {
                'ok': False,
                'task': task_name,
                'sql': '',
                'summary': summary,
                'warnings': warnings,
                'risk_level': 'blocked',
                'rejected_reason': f'SQL 优化守卫拦截破坏性语句：{verb.upper()}',
                'safety': safety,
                'raw_json': parsed_json,
            }
    if task_name == 'sql.draft' and verb in {'drop', 'truncate', 'grant', 'revoke'}:
        return {
            'ok': False,
            'task': task_name,
            'sql': '',
            'summary': summary,
            'warnings': warnings,
            'risk_level': 'blocked',
            'rejected_reason': f'SQL 草案守卫拦截高危语句：{verb.upper()}',
            'safety': safety,
            'raw_json': parsed_json,
        }

    # Authoritative local risk classification (never trust model-claimed risk_level).
    local_risk = 'read' if info.get('is_read') else ('ddl' if info.get('category') == 'ddl' else 'write')
    if local_risk != 'read':
        local_warnings.append(
            f'本草案经本地静态分类为非只读（{info.get("label") or local_risk}），须人工核对后再执行'
        )
    # Local risk warnings always lead and are NEVER truncated or squeezed out by >5 model warnings.
    combined_warnings = [*local_warnings, *model_warnings]
    return {
        'ok': True,
        'task': task_name,
        'sql': sql_text,
        'summary': summary,
        'warnings': combined_warnings,
        'local_warnings': local_warnings,
        'model_warnings': model_warnings,
        'risk_level': local_risk,
        'rejected_reason': '',
        'safety': safety,
        'raw_json': parsed_json,
    }


def guard_sql_output(task: str, raw_text: str) -> str:
    """Validate SQL task output and return ONLY the clean validated SQL string.

    Warnings and risk classifications are returned separately via :func:`inspect_sql_draft`
    and MUST NEVER be concatenated back into the SQL editor text (prevents multi-line
    warning injection via LF/CR/CRLF).
    """
    verdict = inspect_sql_draft(raw_text, task=task)
    if not verdict['ok']:
        raise TaskGuardError(verdict['rejected_reason'] or 'SQL 守卫拦截了不安全输出')
    sql_body = str(verdict['sql']).strip()
    if verdict.get('task') in ('sql.draft', 'sql.optimize'):
        rechecked = [s for s in split_sql_statements(sql_body) if strip_sql_comments(s)]
        if len(rechecked) != 1:
            raise TaskGuardError(f'{verdict.get("task")} 最终输出校验失败：检测到 {len(rechecked)} 条语句')
    return sql_body


def inspect_linux_query(raw_text: str) -> dict[str, Any]:
    """Validate Linux read-only query commands via ``tools.linux_guard``."""
    data = _extract_json_object(raw_text)
    if data is None:
        cleaned_raw = strip_markdown_fence(raw_text)
        data = {
            'summary': cleaned_raw[:500],
            'commands': [line.strip() for line in cleaned_raw.splitlines() if line.strip()],
            'risk': 'unknown',
        }
    commands = data.get('commands')
    if not isinstance(commands, list):
        commands = [str(commands or '').strip()] if commands else []
    cleaned = [str(item).strip() for item in commands if str(item or '').strip()]
    allowed, rejected = inspect_linux_commands(cleaned)
    first_rej = rejected[0] if rejected else None
    if isinstance(first_rej, dict):
        rej_reason = str(first_rej.get('reason') or '')
    elif isinstance(first_rej, (tuple, list)) and len(first_rej) >= 2:
        rej_reason = str(first_rej[1] or '')
    elif first_rej is not None:
        rej_reason = str(first_rej)
    else:
        rej_reason = '未识别到合法只读 Linux 命令'
    return {
        'task': 'linux.query',
        'summary': str(data.get('summary') or '').strip(),
        'commands': cleaned,
        'allowed': allowed,
        'rejected': rejected,
        'risk': str(data.get('risk') or ('safe' if (allowed and not rejected) else 'blocked')),
        'ok': bool(allowed and not rejected),
        'error': '' if (allowed and not rejected) else rej_reason,
    }


def _reject_mongo(raw_item: Any, reason: str, *, summary: str = '', intent: str = '',
                  database: str = '', collection: str = '', warnings: list[str] | None = None) -> dict[str, Any]:
    return {
        'task': 'mongo.query',
        'summary': summary,
        'intent': intent,
        'database': database,
        'collection': collection,
        'operation': '',
        'query': None,
        'allowed': [],
        'rejected': [{'item': raw_item, 'reason': reason}],
        'risk': 'blocked',
        'risk_level': 'blocked',
        'warnings': list(warnings or []),
        'ok': False,
        'error': reason,
    }


def inspect_mongo_query(raw_text: str) -> dict[str, Any]:
    """Validate MongoDB quick-task output using ``tools.data_center.nosql_policy``."""
    cleaned = strip_markdown_fence(raw_text)
    if not cleaned:
        return _reject_mongo('', 'Mongo 查询草案为空')
    if _MONGO_SHELL_WRITE_RE.search(cleaned):
        return _reject_mongo(cleaned[:240], 'Mongo 守卫拦截写操作或破坏性命令（drop/delete/insert/update）')

    data = _extract_json_object(cleaned)
    if data is None:
        return _reject_mongo(cleaned[:240], 'Mongo 查询草案必须为合法 JSON 对象')

    summary = str(data.get('summary') or '').strip()
    intent = str(data.get('intent') or '').strip()
    database = str(data.get('database') or '').strip()
    collection = str(data.get('collection') or data.get('collection_id') or '').strip()
    raw_warnings = data.get('warnings')
    warnings = (
        [str(w).strip() for w in raw_warnings if str(w or '').strip()]
        if isinstance(raw_warnings, list)
        else ([str(raw_warnings).strip()] if isinstance(raw_warnings, str) and raw_warnings.strip() else [])
    )

    # Detect dangerous embedded command/shell strings inside any JSON field.
    for key, val in data.items():
        if isinstance(val, str) and _MONGO_SHELL_WRITE_RE.search(val):
            return _reject_mongo(
                val[:240],
                f'Mongo 字段 {key} 包含禁止的写操作或破坏性命令',
                summary=summary, intent=intent, database=database, collection=collection, warnings=warnings,
            )
        if key == 'commands' and isinstance(val, list):
            for cmd in val:
                if isinstance(cmd, str) and _MONGO_SHELL_WRITE_RE.search(cmd):
                    return _reject_mongo(
                        cmd[:240],
                        'Mongo 守卫拦截写操作或破坏性命令',
                        summary=summary, intent=intent, database=database, collection=collection, warnings=warnings,
                    )

    raw_op = str(data.get('operation') or '').strip()
    if raw_op:
        op_lower = raw_op.casefold()
        if op_lower in _MONGO_WRITE_OPS:
            return _reject_mongo(
                raw_op,
                f'Mongo 守卫拦截写操作：{raw_op}',
                summary=summary, intent=intent, database=database, collection=collection, warnings=warnings,
            )
        operation = op_lower
    elif 'pipeline' in data and data.get('pipeline') is not None:
        operation = 'aggregate'
    else:
        operation = 'find'

    if operation not in MONGO_READ_OPERATIONS:
        return _reject_mongo(
            operation,
            f'Mongo 操作不在只读白名单中：{operation}',
            summary=summary, intent=intent, database=database, collection=collection, warnings=warnings,
        )

    request_payload: dict[str, Any] = {
        'collection_id': collection or '{collection}',
        'operation': operation,
    }
    for field in ('filter', 'projection', 'sort', 'pipeline', 'limit'):
        if field in data and data[field] is not None:
            request_payload[field] = data[field]

    # Validate via authoritative Data Center NoSQL policy (recursively blocks $out/$merge/$where/$function/unknown $ops)
    decision = validate_mongo_request(request_payload)
    if not decision.allowed:
        return _reject_mongo(
            request_payload,
            decision.message or 'Mongo 查询未通过只读策略校验',
            summary=summary, intent=intent, database=database, collection=collection, warnings=warnings,
        )

    # Extra defense: ensure any top-level extra fields don't sneak forbidden $ operators
    for extra_key in ('filter', 'projection', 'sort'):
        if extra_key in request_payload:
            try:
                reject_mongo_unsafe(request_payload[extra_key], extra_key)
            except NoSQLPolicyError as exc:
                return _reject_mongo(
                    request_payload,
                    exc.message,
                    summary=summary, intent=intent, database=database, collection=collection, warnings=warnings,
                )

    normalized_query = dict(decision.arguments)
    if collection:
        normalized_query['collection'] = collection
    if database:
        normalized_query['database'] = database
    return {
        'task': 'mongo.query',
        'summary': summary,
        'intent': intent,
        'database': database,
        'collection': collection or normalized_query.get('collection_id', ''),
        'operation': operation,
        'query': normalized_query,
        'allowed': [normalized_query],
        'rejected': [],
        'risk': 'safe',
        'risk_level': 'read',
        'warnings': warnings,
        'ok': True,
        'error': '',
    }


def _validate_single_redis_command(cmd_text: str) -> tuple[bool, str, str]:
    raw = str(cmd_text or '').strip()
    if not raw:
        return False, '', 'Redis 命令为空'
    if _REDIS_SHELL_META_RE.search(raw):
        return False, '', 'Redis 命令包含换行或非法分隔符'
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return False, '', 'Redis 命令为空'
    verb = tokens[0].upper()
    if verb in _REDIS_QUICK_FORBIDDEN_OPS:
        return False, '', f'Redis 守卫拦截写/危险命令：{verb}'
    if verb not in _REDIS_QUICK_READ_OPS:
        return False, '', f'Redis 命令不在只读白名单中：{verb}'

    # Structural argument check aligned with DC-02 NoSQL policy where applicable
    if verb in REDIS_READ_OPERATIONS:
        req: dict[str, Any] = {'operation': verb}
        if verb == 'SCAN':
            if len(tokens) >= 2:
                req['cursor'] = tokens[1]
            # Parse optional MATCH <pattern> COUNT <limit>
            idx = 2
            while idx < len(tokens):
                kw = tokens[idx].upper()
                if kw == 'MATCH' and idx + 1 < len(tokens):
                    req['pattern'] = tokens[idx + 1]
                    idx += 2
                elif kw == 'COUNT' and idx + 1 < len(tokens):
                    try:
                        req['limit'] = min(100, max(1, int(tokens[idx + 1])))
                    except ValueError:
                        return False, '', 'SCAN COUNT 参数必须是正整数'
                    idx += 2
                else:
                    idx += 1
        else:
            if len(tokens) < 2 or not tokens[1].strip():
                return False, '', f'Redis {verb} 命令缺少 key 参数'
            req['key'] = tokens[1]
        decision = validate_redis_request(req)
        if not decision.allowed:
            return False, '', decision.message or f'Redis {verb} 参数校验失败'
    elif verb not in {'PING', 'DBSIZE', 'INFO'}:
        if len(tokens) < 2 or not tokens[1].strip():
            return False, '', f'Redis {verb} 命令缺少 key 参数'

    return True, raw, ''


def inspect_redis_query(raw_text: str) -> dict[str, Any]:
    """Validate Redis quick-task output against read-only Redis policy."""
    cleaned_raw = strip_markdown_fence(raw_text)
    data = _extract_json_object(cleaned_raw)
    if data is None:
        lines = [line.strip() for line in cleaned_raw.splitlines() if line.strip()]
        data = {
            'summary': '',
            'intent': '',
            'key': '',
            'commands': lines,
            'warnings': [],
        }

    summary = str(data.get('summary') or '').strip()
    intent = str(data.get('intent') or '').strip()
    key = str(data.get('key') or '').strip()
    raw_warnings = data.get('warnings')
    warnings = (
        [str(w).strip() for w in raw_warnings if str(w or '').strip()]
        if isinstance(raw_warnings, list)
        else ([str(raw_warnings).strip()] if isinstance(raw_warnings, str) and raw_warnings.strip() else [])
    )

    raw_commands = data.get('commands')
    if isinstance(raw_commands, list):
        candidates = [str(item).strip() for item in raw_commands if str(item or '').strip()]
    elif isinstance(raw_commands, str) and raw_commands.strip():
        candidates = [raw_commands.strip()]
    elif isinstance(data.get('operation'), str) and data['operation'].strip():
        op = str(data['operation']).strip().upper()
        parts = [op]
        if op == 'SCAN':
            parts.append(str(data.get('cursor') if data.get('cursor') is not None else '0'))
            if data.get('pattern'):
                parts.extend(['MATCH', str(data['pattern'])])
            if data.get('limit') is not None:
                parts.extend(['COUNT', str(data['limit'])])
        elif key:
            parts.append(key)
        candidates = [' '.join(parts)]
    else:
        candidates = []

    allowed: list[str] = []
    rejected: list[dict[str, str]] = []
    for cmd in candidates:
        ok, norm_cmd, reason = _validate_single_redis_command(cmd)
        if ok:
            allowed.append(norm_cmd)
        else:
            rejected.append({'command': cmd, 'reason': reason})

    ok = bool(allowed and not rejected)
    error = ''
    if rejected:
        error = '; '.join(item['reason'] for item in rejected)
    elif not allowed:
        error = '未生成有效只读 Redis 命令'

    return {
        'task': 'redis.query',
        'summary': summary,
        'intent': intent,
        'key': key,
        'commands': candidates,
        'allowed': allowed,
        'rejected': rejected,
        'risk': 'safe' if ok else 'blocked',
        'risk_level': 'read' if ok else 'blocked',
        'warnings': warnings,
        'ok': ok,
        'error': error,
    }


def inspect_task_output(task: str, content: str, *, structured_sql: bool = False) -> str | dict[str, Any]:
    """Dispatch model output to the domain-appropriate quick-task guard."""
    name = str(task or '').strip().lower()
    if name.startswith('sql.'):
        if structured_sql:
            verdict = inspect_sql_draft(content, task=name)
            if not verdict['ok']:
                raise TaskGuardError(verdict['rejected_reason'] or 'SQL 守卫拦截了不安全输出')
            verdict['sql'] = guard_sql_output(name, content)
            return verdict
        return guard_sql_output(name, content)
    if name == 'linux.query':
        return inspect_linux_query(content)
    if name == 'mongo.query':
        return inspect_mongo_query(content)
    if name == 'redis.query':
        return inspect_redis_query(content)
    # Fail-closed for any unknown custom quick task: default to linux read-only guard
    return inspect_linux_query(content)


def run_quick_task(
    task: str,
    user_text: str,
    *,
    context: str = '',
    cfg=None,
    skill_resolver=None,
    project_loader=None,
    project_context_builder=None,
    completion_fn=None,
    structured_sql: bool = False,
):
    """Execute one PengTools quick task with domain-specific guard routing."""
    from tools.harness_project import (
        active_project_id,
        find_task,
        load_project,
        project_context,
    )

    name = str(task or '').strip()
    entry = find_task(name, scope='quick_task')
    if entry and not entry['enabled']:
        raise IntranetLlmError(f'任务已停用：{task}')
    if not entry or not str(entry.get('file') or '').strip():
        raise IntranetLlmError(f'未知任务：{task}')
    prompt = str(user_text or '').strip()
    extra = str(context or '').strip()
    if extra:
        if len(extra) > 8000:
            extra = extra[-8000:]
        prompt = f'{prompt}\n\n---\n上下文：\n{extra}'.strip()
    if not prompt:
        raise IntranetLlmError('请先输入自然语言或选中内容')

    settings = cfg if isinstance(cfg, dict) else load_ai_local()
    if completion_fn is None and not is_enabled(settings):
        raise IntranetLlmError('未启用内网模型，请先在设置中填写 URL 并探测')

    pid = active_project_id(settings)
    loader = project_loader or load_project
    try:
        project = loader(pid) if pid else {}
    except ValueError as exc:
        raise IntranetLlmError(str(exc)) from None

    ctx_builder = project_context_builder or project_context
    hint = ctx_builder(project) if project else ''
    if hint:
        prompt = f'{prompt}\n\n---\n项目约定：\n{hint}'.strip()

    system_text = skill_resolver(name, project) if callable(skill_resolver) else ''
    call_llm = completion_fn or chat_completions
    content = call_llm(
        [
            {'role': 'system', 'content': system_text},
            {'role': 'user', 'content': prompt},
        ],
        cfg=settings,
    )
    return inspect_task_output(name, content, structured_sql=structured_sql)
