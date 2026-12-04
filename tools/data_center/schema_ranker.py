# -*- coding: utf-8 -*-
"""Pure local schema candidate ranking for Data Center Agent prompt hints.

Combines allowlist-filtered table/column matching with Chinese domain synonym
normalization (extracted from legacy tameng_agent) without touching any DB or UI.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any


_STOP_ASCII = frozenset({
    "select", "from", "where", "count", "limit", "order", "group",
    "table", "sql", "query", "data", "and", "or", "by", "asc", "desc",
})

_FIELD_SYNONYMS: dict[str, tuple[str, ...]] = {
    "创建日期": ("创建日期", "创建时间", "create date", "created date", "createdate", "create_date", "created_date"),
    "创建时间": ("创建时间", "创建日期", "create time", "created time", "createtime", "create_time", "created_time"),
    "更新时间": ("更新时间", "修改时间", "update time", "updated time", "updatetime", "update_time", "modify_time"),
    "保单号": ("保单号", "policy no", "policyno", "policy_no"),
    "机构": ("机构", "归属机构", "comcode", "com_code", "org_code", "branch"),
    "状态": ("状态", "status", "state", "flag"),
}


def _norm_ident(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _synonym_bonus(zh_tokens: Sequence[str], col_blobs: Sequence[tuple[str, str]]) -> int:
    if not zh_tokens or not col_blobs:
        return 0
    bonus = 0
    for term in zh_tokens:
        for key, variants in _FIELD_SYNONYMS.items():
            if term != key and term not in variants:
                continue
            norm_variants = {_norm_ident(v) for v in variants if v.isascii()}
            for cname_fold, ccomment in col_blobs:
                if (ccomment and any(v in ccomment for v in variants if not v.isascii())) or (
                    _norm_ident(cname_fold) in norm_variants
                ):
                    bonus += 12
                    break
    return min(24, bonus)


def rank_local_schema_candidates(
    snapshot: Mapping[str, Any] | None,
    prompt: str,
    allowed_schemas: Sequence[str],
    *,
    max_tables: int = 8,
    max_chars: int = 2400,
) -> str:
    """Build a bounded, schema-allowlist-filtered local metadata hint."""
    if not isinstance(snapshot, Mapping) or not allowed_schemas:
        return ""
    objects = snapshot.get("objects")
    if not isinstance(objects, (list, tuple)) or not objects:
        return ""
    allowed_fold = {str(s or "").strip().casefold() for s in allowed_schemas if str(s or "").strip()}
    if not allowed_fold:
        return ""
    prompt_text = str(prompt or "").strip()
    ascii_tokens = [
        tok.casefold()
        for tok in re.findall(r"[A-Za-z0-9_]{2,}", prompt_text)
        if tok.casefold() not in _STOP_ASCII
    ]
    zh_tokens = re.findall(r"[\u4e00-\u9fff]{2,}", prompt_text)

    candidates: list[tuple[int, str, str, list[str]]] = []
    allowed_entries: list[tuple[str, str, list[str]]] = []
    for entry in objects:
        if not isinstance(entry, Mapping):
            continue
        owner = str(entry.get("owner") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not owner or not name or owner.casefold() not in allowed_fold:
            continue
        fq = f"{owner}.{name}"
        name_fold = name.casefold()
        fq_fold = fq.casefold()
        norm_name = _norm_ident(name)
        comment = str(entry.get("comment") or "").strip()
        raw_cols = entry.get("columns") or ()
        col_names: list[str] = []
        col_search_blobs: list[tuple[str, str]] = []
        if isinstance(raw_cols, (list, tuple)):
            for col in raw_cols[:24]:
                if isinstance(col, Mapping):
                    cname = str(col.get("name") or "").strip()
                    ccomment = str(col.get("comment") or "").strip()
                else:
                    cname = str(col or "").strip()
                    ccomment = ""
                if cname:
                    col_names.append(cname)
                    col_search_blobs.append((cname.casefold(), ccomment))
        allowed_entries.append((fq, comment, col_names))
        score = 0
        for tok in ascii_tokens:
            norm_tok = _norm_ident(tok)
            if tok == name_fold or tok == fq_fold or (norm_tok and norm_tok == norm_name):
                score += 100
            elif name_fold.startswith(tok) or tok.startswith(name_fold):
                score += 55
            elif tok in name_fold:
                score += 35
            elif comment and tok in comment.casefold():
                score += 20
            else:
                col_hits = sum(1 for cn, _cc in col_search_blobs if tok == cn or tok in cn)
                if col_hits:
                    score += min(20, col_hits * 8)
        for tok in zh_tokens:
            if comment and tok in comment:
                score += 30
            else:
                col_hits = sum(1 for _cn, cc in col_search_blobs if cc and tok in cc)
                if col_hits:
                    score += min(18, col_hits * 6)
        score += _synonym_bonus(zh_tokens, col_search_blobs)
        if score > 0:
            candidates.append((score, fq, comment, col_names))

    selected: list[tuple[str, str, list[str]]] = []
    if candidates:
        candidates.sort(key=lambda item: (-item[0], item[1]))
        selected = [(fq, comment, cols) for _sc, fq, comment, cols in candidates[:max_tables]]
    elif len(allowed_entries) <= 20:
        selected = allowed_entries[:max_tables]
    if not selected:
        return ""

    lines = [
        "Local scanned schema candidates (strictly within the allowed schema; prefer exact schema-qualified names below and still verify data/counts with query_readonly):",
    ]
    total_len = len(lines[0])
    for fq, comment, cols in selected:
        head = f"- {fq}"
        if comment:
            head += f" ({comment[:40]})"
        if cols:
            col_preview = ", ".join(cols[:14])
            if len(cols) > 14:
                col_preview += f", … (+{len(cols) - 14})"
            line = f"{head}: {col_preview}"
        else:
            line = head
        if total_len + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total_len += len(line) + 1
    return "\n".join(lines) if len(lines) > 1 else ""


__all__ = ["rank_local_schema_candidates"]
