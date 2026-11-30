# -*- coding: utf-8 -*-
"""数据中心「零 SQL 业务速查收藏卡」：参数化只读 SQL 提取、渲染与 sql_guard 强校验。"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any

from config import SQL_QUICK_CARDS_FILE, ensure_config_dir
from tools.sql_guard import classify_statement, split_sql_statements, strip_sql_comments


class SqlQuickCardError(ValueError):
    """参数化只读速查卡校验或渲染错误。"""


BUILTIN_SAMPLE_CARDS: tuple[dict[str, Any], ...] = (
    {
        'id': 'builtin-prpdcode-lookup',
        'title': '码表字典速查（按代码类型）',
        'dialect': 'oracle',
        'sql': 'SELECT CODETYPE, CODECODE, CODECNAME, VALIDSTATUS\nFROM PRPDCODE\nWHERE CODETYPE = :code_type\n  AND ROWNUM <= 100',
        'builtin': True,
    },
    {
        'id': 'builtin-code-fuzzy',
        'title': '码表中文名模糊反查',
        'dialect': 'oracle',
        'sql': "SELECT CODETYPE, CODECODE, CODECNAME\nFROM PRPDCODE\nWHERE CODECNAME LIKE '%' || :keyword || '%'\n  AND ROWNUM <= 100",
        'builtin': True,
    },
)

_IDENT_CHARS = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_')
_IDENT_START = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_')


def extract_sql_named_params(sql: str) -> list[str]:
    """提取 SQL 模板中不在引号与注释内的 `:param_name` 命名参数（忽略 `::` 与 `:=`）。"""
    text = str(sql or '')
    params: list[str] = []
    seen: set[str] = set()
    i = 0
    n = len(text)
    state = 'normal'

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if state == 'squote':
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                state = 'normal'
            i += 1
            continue
        if state == 'dquote':
            if ch == '"':
                state = 'normal'
            i += 1
            continue
        if state == 'bquote':
            if ch == '`':
                state = 'normal'
            i += 1
            continue
        if state == 'line_comment':
            if ch == '\n':
                state = 'normal'
            i += 1
            continue
        if state == 'block_comment':
            if ch == '*' and nxt == '/':
                i += 2
                state = 'normal'
                continue
            i += 1
            continue

        if ch == "'":
            state = 'squote'
            i += 1
            continue
        if ch == '"':
            state = 'dquote'
            i += 1
            continue
        if ch == '`':
            state = 'bquote'
            i += 1
            continue
        if ch == '-' and nxt == '-':
            state = 'line_comment'
            i += 2
            continue
        if ch == '/' and nxt == '*':
            state = 'block_comment'
            i += 2
            continue

        if ch == ':':
            if nxt in (':', '='):
                i += 2
                continue
            if nxt in _IDENT_START:
                j = i + 1
                while j < n and text[j] in _IDENT_CHARS:
                    j += 1
                name = text[i + 1:j]
                if name and name not in seen:
                    seen.add(name)
                    params.append(name)
                i = j
                continue
        i += 1

    return params


def _substitute_named_params(sql_template: str, replacer) -> str:
    text = str(sql_template or '')
    out: list[str] = []
    i = 0
    n = len(text)
    state = 'normal'

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if state == 'squote':
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                state = 'normal'
            i += 1
            continue
        if state == 'dquote':
            out.append(ch)
            if ch == '"':
                state = 'normal'
            i += 1
            continue
        if state == 'bquote':
            out.append(ch)
            if ch == '`':
                state = 'normal'
            i += 1
            continue
        if state == 'line_comment':
            out.append(ch)
            if ch == '\n':
                state = 'normal'
            i += 1
            continue
        if state == 'block_comment':
            out.append(ch)
            if ch == '*' and nxt == '/':
                out.append(nxt)
                i += 2
                state = 'normal'
                continue
            i += 1
            continue

        if ch == "'":
            state = 'squote'
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            state = 'dquote'
            out.append(ch)
            i += 1
            continue
        if ch == '`':
            state = 'bquote'
            out.append(ch)
            i += 1
            continue
        if ch == '-' and nxt == '-':
            state = 'line_comment'
            out.append(ch)
            out.append(nxt)
            i += 2
            continue
        if ch == '/' and nxt == '*':
            state = 'block_comment'
            out.append(ch)
            out.append(nxt)
            i += 2
            continue

        if ch == ':':
            if nxt in (':', '='):
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            if nxt in _IDENT_START:
                j = i + 1
                while j < n and text[j] in _IDENT_CHARS:
                    j += 1
                name = text[i + 1:j]
                out.append(replacer(name))
                i = j
                continue
        out.append(ch)
        i += 1

    return ''.join(out)


def validate_quick_card_template(sql_template: str, dialect: str = 'oracle') -> list[str]:
    """校验速查卡 SQL 必须为单条只读查询语句，返回提取出的参数名列表。"""
    cleaned = strip_sql_comments(sql_template or '').strip()
    if not cleaned:
        raise SqlQuickCardError('SQL 模板不能为空')
    stmts = [s.strip() for s in split_sql_statements(sql_template or '') if strip_sql_comments(s).strip()]
    if len(stmts) != 1:
        raise SqlQuickCardError('业务速查卡仅允许保存单条只读 SELECT 查询（不支持多语句分号拼接）')
    probe = _substitute_named_params(stmts[0], lambda _name: "'__PARAM__'")
    info = classify_statement(probe, str(dialect or 'oracle'))
    if not info.get('is_read') or info.get('needs_confirm'):
        raise SqlQuickCardError(f"业务速查卡仅允许只读查询，已拦截 {info.get('label') or '非查询'} 语句")
    return extract_sql_named_params(stmts[0])


def render_quick_card_sql(
    sql_template: str,
    values: dict[str, Any] | None = None,
    *,
    dialect: str = 'oracle',
) -> str:
    """将用户输入的参数安全转义为单引号字面量并二次通过 sql_guard 校验。"""
    params = validate_quick_card_template(sql_template, dialect=dialect)
    provided = values if isinstance(values, dict) else {}
    for p in params:
        raw_val = provided.get(p)
        if raw_val is None or str(raw_val).strip() == '':
            raise SqlQuickCardError(f'请填写查询参数 :{p}')
        if '\x00' in str(raw_val):
            raise SqlQuickCardError(f'参数 :{p} 包含非法控制字符')

    stmts = [s.strip() for s in split_sql_statements(sql_template or '') if strip_sql_comments(s).strip()]
    stmt = stmts[0]

    def _quote_param(name: str) -> str:
        val = str(provided.get(name) or '').strip()
        escaped = val.replace("'", "''")
        return f"'{escaped}'"

    rendered = _substitute_named_params(stmt, _quote_param).strip()
    # 渲染后二次强校验：确保单条且严格只读
    after_stmts = [s.strip() for s in split_sql_statements(rendered) if strip_sql_comments(s).strip()]
    if len(after_stmts) != 1:
        raise SqlQuickCardError('参数填充后产生多语句，已被安全守卫拦截')
    info = classify_statement(after_stmts[0], str(dialect or 'oracle'))
    if not info.get('is_read') or info.get('needs_confirm'):
        raise SqlQuickCardError('参数填充后未通过只读安全守卫校验')
    return after_stmts[0]


def _normalize_card(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get('title') or '').strip()
    sql = str(raw.get('sql') or '').strip()
    if not title or not sql:
        return None
    dialect = str(raw.get('dialect') or 'oracle').strip().lower() or 'oracle'
    try:
        params = validate_quick_card_template(sql, dialect=dialect)
    except SqlQuickCardError:
        return None
    return {
        'id': str(raw.get('id') or '').strip() or uuid.uuid4().hex[:12],
        'title': title[:80],
        'dialect': dialect,
        'sql': sql,
        'params': params,
        'builtin': bool(raw.get('builtin', False)),
    }


def load_quick_cards(path: str | None = None) -> list[dict[str, Any]]:
    target = path or SQL_QUICK_CARDS_FILE
    loaded_user: list[dict[str, Any]] = []
    has_file = os.path.isfile(target)
    if has_file:
        try:
            with open(target, 'r', encoding='utf-8') as stream:
                data = json.load(stream)
            items = data.get('cards') if isinstance(data, dict) else data
            if isinstance(items, list):
                for raw in items:
                    norm = _normalize_card(raw)
                    if norm:
                        norm['builtin'] = False
                        loaded_user.append(norm)
        except (OSError, ValueError, TypeError):
            loaded_user = []
    if loaded_user or has_file:
        return loaded_user
    # 尚未自定义时返回内置只读示例卡（不写盘）
    out: list[dict[str, Any]] = []
    for sample in BUILTIN_SAMPLE_CARDS:
        norm = _normalize_card(sample)
        if norm:
            out.append(norm)
    return out


def save_quick_cards(cards: list[dict[str, Any]], path: str | None = None) -> list[dict[str, Any]]:
    target = path or SQL_QUICK_CARDS_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)) or '.', exist_ok=True)
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in cards or []:
        norm = _normalize_card(raw)
        if not norm or norm['id'] in seen:
            continue
        seen.add(norm['id'])
        norm_save = {
            'id': norm['id'],
            'title': norm['title'],
            'dialect': norm['dialect'],
            'sql': norm['sql'],
        }
        normalized.append(norm_save)
    tmp = target + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as stream:
        json.dump({'version': 1, 'cards': normalized}, stream, ensure_ascii=False, indent=2)
    os.replace(tmp, target)
    return [_normalize_card(c) for c in normalized if _normalize_card(c)]


def upsert_quick_card(
    title: str,
    sql: str,
    *,
    dialect: str = 'oracle',
    card_id: str = '',
    path: str | None = None,
) -> dict[str, Any]:
    clean_title = str(title or '').strip()
    if not clean_title:
        raise SqlQuickCardError('请填写速查卡名称')
    params = validate_quick_card_template(sql, dialect=dialect)
    existing = load_quick_cards(path)
    cid = str(card_id or '').strip() or uuid.uuid4().hex[:12]
    new_entry = {
        'id': cid,
        'title': clean_title[:80],
        'dialect': str(dialect or 'oracle').strip().lower() or 'oracle',
        'sql': str(sql).strip(),
        'params': params,
        'builtin': False,
    }
    updated: list[dict[str, Any]] = []
    replaced = False
    for item in existing:
        if item.get('id') == cid:
            updated.append(new_entry)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        updated.insert(0, new_entry)
    save_quick_cards(updated, path=path)
    return new_entry


def delete_quick_card(card_id: str, *, path: str | None = None) -> list[dict[str, Any]]:
    existing = load_quick_cards(path)
    kept = [item for item in existing if item.get('id') != card_id]
    return save_quick_cards(kept, path=path)
