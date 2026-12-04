# -*- coding: utf-8 -*-
"""Four-stage deterministic edit engine + atomic multi-edit + nearest-match diagnostics."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

from .sandbox import _normalize_newlines


class EditMatchStage(str, Enum):
    EXACT = "exact"                         # 1. 归一化换行后完全精确唯一匹配
    STRIPPED_LINENO = "stripped_lineno"     # 2. 剥离每行一致的 `^\s*\d+:\s?` 前缀后唯一匹配
    TRIMMED_TRAILING = "trimmed_trailing"   # 3. 忽略行尾多余空格/Tab 后唯一匹配
    RELATIVE_INDENT = "relative_indent"     # 4. 保持块内相对缩进结构、对齐原文件基准缩进唯一匹配


@dataclass(frozen=True, slots=True)
class EditAttemptResult:
    ok: bool
    stage: EditMatchStage | None
    updated_source: str = ""
    updated_view: str = ""
    unified_diff: str = ""
    error: str = ""
    match_count: int = 0
    nearest_candidates: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class MultiEditAttemptResult:
    ok: bool
    stages: tuple[EditMatchStage, ...] = ()
    updated_source: str = ""
    updated_view: str = ""
    unified_diff: str = ""
    error: str = ""
    failed_index: int | None = None
    nearest_candidates: tuple[dict[str, Any], ...] = ()


_LINENO_PREFIX_RE = re.compile(r"^\s*\d+:\s?")
_LEADING_WS_RE = re.compile(r"^[ \t]*")


def _count_occurrences(text: str, needle: str) -> int:
    if not needle:
        return 0
    count = 0
    offset = 0
    while True:
        found = text.find(needle, offset)
        if found < 0:
            return count
        count += 1
        offset = found + 1


def _build_normalized_index(source: str) -> tuple[str, list[int], list[int]]:
    normalized_parts: list[str] = []
    source_starts: list[int] = []
    source_ends: list[int] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\r":
            end = index + 2 if index + 1 < length and source[index + 1] == "\n" else index + 1
            normalized_parts.append("\n")
            source_starts.append(index)
            source_ends.append(end)
            index = end
        else:
            normalized_parts.append(char)
            source_starts.append(index)
            source_ends.append(index + 1)
            index += 1
    return "".join(normalized_parts), source_starts, source_ends


def _replace_in_source_text(source: str, old_str: str, new_str: str, newline: str):
    """Replace a unique exact match in the normalized view, preserving source EOLs."""
    normalized, source_starts, source_ends = _build_normalized_index(source)
    needle = _normalize_newlines(old_str)
    matches = _count_occurrences(normalized, needle)
    if not needle or matches != 1:
        return None, normalized, matches
    start = normalized.find(needle)
    end = start + len(needle)
    source_start = source_starts[start]
    source_end = source_ends[end - 1]
    inserted = _normalize_newlines(new_str).replace("\n", newline)
    changed_source = source[:source_start] + inserted + source[source_end:]
    return changed_source, _normalize_newlines(changed_source), matches


def _strip_consistent_lineno_prefix(text: str) -> tuple[bool, str]:
    """Strip ``^\\s*\\d+:\\s?`` only when EVERY non-empty line carries it."""
    norm = _normalize_newlines(text)
    lines = norm.split("\n")
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return False, norm
    if not all(_LINENO_PREFIX_RE.match(line) for line in non_empty):
        return False, norm
    stripped_lines = [_LINENO_PREFIX_RE.sub("", line, count=1) if line.strip() else line for line in lines]
    return True, "\n".join(stripped_lines)


def _split_source_lines_with_spans(source: str) -> list[tuple[str, int, int, str]]:
    """Return ``(content_without_eol, line_start, content_end, eol)`` for each line."""
    out: list[tuple[str, int, int, str]] = []
    pos = 0
    length = len(source)
    if length == 0:
        return [("", 0, 0, "")]
    while pos < length:
        start = pos
        while pos < length and source[pos] not in ("\r", "\n"):
            pos += 1
        content_end = pos
        if pos < length:
            if source[pos] == "\r":
                if pos + 1 < length and source[pos + 1] == "\n":
                    eol = "\r\n"
                    pos += 2
                else:
                    eol = "\r"
                    pos += 1
            else:
                eol = "\n"
                pos += 1
        else:
            eol = ""
        out.append((source[start:content_end], start, content_end, eol))
    if source.endswith(("\r\n", "\n", "\r")):
        out.append(("", length, length, ""))
    return out


def _splice_line_span(
    source: str,
    spans: list[tuple[str, int, int, str]],
    start_idx: int,
    count: int,
    replacement_lines: list[str],
    newline: str,
) -> str:
    """Replace lines ``[start_idx : start_idx + count]`` while preserving surrounding EOLs."""
    span_start = spans[start_idx][1]
    span_end = spans[start_idx + count - 1][2]
    replaced = newline.join(replacement_lines)
    return source[:span_start] + replaced + source[span_end:]


def _leading_ws(line: str) -> str:
    m = _LEADING_WS_RE.match(line)
    return m.group(0) if m else ""


def _reindent_replacement(
    old_lines: list[str],
    src_lines: list[str],
    new_lines: list[str],
) -> list[str]:
    """Shift ``new_lines`` from ``old_lines`` base indent to ``src_lines`` base indent."""
    old_non_empty = [line for line in old_lines if line.strip()]
    src_non_empty = [line for line in src_lines if line.strip()]
    if not old_non_empty or not src_non_empty:
        return list(new_lines)
    old_base = min((_leading_ws(line) for line in old_non_empty), key=len)
    src_base = min((_leading_ws(line) for line in src_non_empty), key=len)
    if old_base == src_base:
        return list(new_lines)
    adjusted: list[str] = []
    for line in new_lines:
        if not line.strip():
            adjusted.append("")
            continue
        if old_base and line.startswith(old_base):
            adjusted.append(src_base + line[len(old_base):])
        else:
            lead = _leading_ws(line)
            strip_len = min(len(lead), len(old_base))
            adjusted.append(src_base + line[strip_len:])
    return adjusted


def _find_nearest_candidates(
    source_lines: list[str],
    old_lines: list[str],
    *,
    top_k: int = 3,
    min_similarity: float = 0.35,
) -> tuple[dict[str, Any], ...]:
    """Return up to ``top_k`` closest line windows when an edit fails with 0 matches."""
    target_lines = [line.strip() for line in old_lines if line.strip()]
    if not target_lines or not source_lines:
        return ()
    window = max(1, len(old_lines))
    target_blob = "\n".join(target_lines)
    target_tokens = set(re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", target_blob.lower()))
    scored: list[tuple[float, int, int]] = []
    max_start = max(0, len(source_lines) - window)
    step = 1 if len(source_lines) <= 2000 else max(1, window // 2)
    for idx in range(0, max_start + 1, step):
        chunk = source_lines[idx : idx + window]
        chunk_stripped = [line.strip() for line in chunk if line.strip()]
        if not chunk_stripped:
            continue
        chunk_blob = "\n".join(chunk_stripped)
        if target_tokens and len(source_lines) > 300:
            chunk_tokens = set(re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", chunk_blob.lower()))
            overlap = len(target_tokens & chunk_tokens) / max(1, len(target_tokens))
            if overlap < 0.2:
                continue
        ratio = difflib.SequenceMatcher(None, target_blob, chunk_blob).ratio()
        if ratio >= min_similarity:
            scored.append((ratio, idx, min(len(source_lines), idx + window)))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[dict[str, Any]] = []
    for ratio, start_idx, end_idx in scored:
        if any(abs(start_idx - (prev["start_line"] - 1)) < max(1, window // 2) for prev in chosen):
            continue
        excerpt_lines = source_lines[start_idx : min(end_idx, start_idx + 8)]
        excerpt = "\n".join(f"{start_idx + i + 1}: {ln}" for i, ln in enumerate(excerpt_lines))
        if len(excerpt) > 400:
            excerpt = excerpt[:397] + "..."
        chosen.append({
            "start_line": start_idx + 1,
            "end_line": end_idx,
            "similarity": round(ratio, 3),
            "excerpt": excerpt,
        })
        if len(chosen) >= top_k:
            break
    return tuple(chosen)


def _unified_diff(before: str, after: str, *, path: str = "") -> str:
    label = path or "file"
    diff_lines = list(difflib.unified_diff(
        _normalize_newlines(before).splitlines(keepends=True),
        _normalize_newlines(after).splitlines(keepends=True),
        fromfile=f"a/{label}",
        tofile=f"b/{label}",
        n=3,
    ))
    return "".join(diff_lines)


def apply_single_edit(
    source: str,
    old_str: str,
    new_str: str,
    newline: str,
    *,
    path: str = "",
) -> EditAttemptResult:
    """Apply one edit through the 4-stage deterministic matching pipeline."""
    if not old_str:
        return EditAttemptResult(ok=False, stage=None, error="old_str 不能为空")

    # Stage 1: EXACT
    changed, view, matches = _replace_in_source_text(source, old_str, new_str, newline)
    if matches == 1 and changed is not None:
        return EditAttemptResult(
            ok=True,
            stage=EditMatchStage.EXACT,
            updated_source=changed,
            updated_view=view,
            unified_diff=_unified_diff(source, changed, path=path),
            match_count=1,
        )
    if matches > 1:
        return EditAttemptResult(
            ok=False,
            stage=EditMatchStage.EXACT,
            error=f"old_str 匹配 {matches} 处，拒绝执行不明确的编辑",
            match_count=matches,
        )

    # Stage 2: STRIPPED_LINENO (strip consistent `^\s*\d+:\s?` prefix copied from read_file)
    eff_old = _normalize_newlines(old_str)
    eff_new = _normalize_newlines(new_str)
    had_lineno, stripped_old = _strip_consistent_lineno_prefix(eff_old)
    if had_lineno and stripped_old:
        new_had_lineno, stripped_new = _strip_consistent_lineno_prefix(eff_new)
        eff_old = stripped_old
        if new_had_lineno:
            eff_new = stripped_new
        changed, view, matches = _replace_in_source_text(source, eff_old, eff_new, newline)
        if matches == 1 and changed is not None:
            return EditAttemptResult(
                ok=True,
                stage=EditMatchStage.STRIPPED_LINENO,
                updated_source=changed,
                updated_view=view,
                unified_diff=_unified_diff(source, changed, path=path),
                match_count=1,
            )
        if matches > 1:
            return EditAttemptResult(
                ok=False,
                stage=EditMatchStage.STRIPPED_LINENO,
                error=f"剥离行号前缀后仍匹配 {matches} 处，拒绝执行不明确的编辑",
                match_count=matches,
            )

    spans = _split_source_lines_with_spans(source)
    source_lines = [entry[0] for entry in spans]
    old_lines = eff_old.split("\n")
    new_lines = eff_new.split("\n")
    m = len(old_lines)

    # Stage 3: TRIMMED_TRAILING (ignore trailing spaces/tabs per line)
    if m <= len(source_lines):
        old_trimmed = [line.rstrip(" \t") for line in old_lines]
        hits: list[int] = []
        for idx in range(len(source_lines) - m + 1):
            if all(source_lines[idx + k].rstrip(" \t") == old_trimmed[k] for k in range(m)):
                hits.append(idx)
        if len(hits) == 1:
            changed = _splice_line_span(source, spans, hits[0], m, new_lines, newline)
            return EditAttemptResult(
                ok=True,
                stage=EditMatchStage.TRIMMED_TRAILING,
                updated_source=changed,
                updated_view=_normalize_newlines(changed),
                unified_diff=_unified_diff(source, changed, path=path),
                match_count=1,
            )
        if len(hits) > 1:
            return EditAttemptResult(
                ok=False,
                stage=EditMatchStage.TRIMMED_TRAILING,
                error=f"忽略行尾空白后匹配 {len(hits)} 处，拒绝执行不明确的编辑",
                match_count=len(hits),
            )

    # Stage 4: RELATIVE_INDENT (preserve internal relative indentation, align base indent to source)
    old_non_empty = [line for line in old_lines if line.strip()]
    if old_non_empty and m <= len(source_lines):
        old_base = min((_leading_ws(line) for line in old_non_empty), key=len)
        if all(line.startswith(old_base) for line in old_non_empty):
            old_rel = [
                (line[len(old_base):].rstrip(" \t") if line.strip() else "")
                for line in old_lines
            ]
            rel_hits: list[int] = []
            for idx in range(len(source_lines) - m + 1):
                window_lines = source_lines[idx : idx + m]
                if any(bool(window_lines[k].strip()) != bool(old_lines[k].strip()) for k in range(m)):
                    continue
                src_non_empty = [line for line in window_lines if line.strip()]
                if not src_non_empty:
                    continue
                src_base = min((_leading_ws(line) for line in src_non_empty), key=len)
                if not all(line.startswith(src_base) for line in src_non_empty):
                    continue
                if all(
                    (window_lines[k][len(src_base):].rstrip(" \t") if window_lines[k].strip() else "") == old_rel[k]
                    for k in range(m)
                ):
                    rel_hits.append(idx)
            if len(rel_hits) == 1:
                hit_idx = rel_hits[0]
                reindented = _reindent_replacement(old_lines, source_lines[hit_idx : hit_idx + m], new_lines)
                changed = _splice_line_span(source, spans, hit_idx, m, reindented, newline)
                return EditAttemptResult(
                    ok=True,
                    stage=EditMatchStage.RELATIVE_INDENT,
                    updated_source=changed,
                    updated_view=_normalize_newlines(changed),
                    unified_diff=_unified_diff(source, changed, path=path),
                    match_count=1,
                )
            if len(rel_hits) > 1:
                return EditAttemptResult(
                    ok=False,
                    stage=EditMatchStage.RELATIVE_INDENT,
                    error=f"按相对缩进匹配 {len(rel_hits)} 处，拒绝执行不明确的编辑",
                    match_count=len(rel_hits),
                )

    candidates = _find_nearest_candidates(source_lines, old_lines)
    hint = ""
    if candidates:
        lines_hint = "、".join(f"L{c['start_line']}-{c['end_line']}({c['similarity']:.0%})" for c in candidates)
        hint = f"；最相近位置：{lines_hint}"
    return EditAttemptResult(
        ok=False,
        stage=None,
        error=f"未找到匹配 old_str 的内容（已尝试精确/去行号/去行尾空白/相对缩进匹配）{hint}",
        match_count=0,
        nearest_candidates=candidates,
    )


def apply_multi_edit(
    source: str,
    edits: Sequence[dict[str, Any]],
    newline: str,
    *,
    path: str = "",
) -> MultiEditAttemptResult:
    """Atomically apply an ordered sequence of edits to one file in memory."""
    if not edits:
        return MultiEditAttemptResult(ok=False, error="edits 不能为空", failed_index=0)
    if len(edits) > 20:
        return MultiEditAttemptResult(ok=False, error="单次 multi_edit 最多包含 20 条编辑", failed_index=20)
    current = source
    stages: list[EditMatchStage] = []
    for idx, item in enumerate(edits):
        if not isinstance(item, dict):
            return MultiEditAttemptResult(ok=False, error=f"edits[{idx}] 必须是对象", failed_index=idx)
        old_str = item.get("old_str")
        new_str = item.get("new_str")
        if not isinstance(old_str, str) or not old_str or not isinstance(new_str, str):
            return MultiEditAttemptResult(
                ok=False,
                error=f"edits[{idx}] 必须包含非空字符串 old_str 与字符串 new_str",
                failed_index=idx,
            )
        attempt = apply_single_edit(current, old_str, new_str, newline, path=path)
        if not attempt.ok or attempt.stage is None:
            return MultiEditAttemptResult(
                ok=False,
                error=f"edits[{idx}] 失败：{attempt.error}",
                failed_index=idx,
                nearest_candidates=attempt.nearest_candidates,
            )
        current = attempt.updated_source
        stages.append(attempt.stage)
    return MultiEditAttemptResult(
        ok=True,
        stages=tuple(stages),
        updated_source=current,
        updated_view=_normalize_newlines(current),
        unified_diff=_unified_diff(source, current, path=path),
    )


__all__ = [
    "EditAttemptResult",
    "EditMatchStage",
    "MultiEditAttemptResult",
    "_count_occurrences",
    "_replace_in_source_text",
    "apply_multi_edit",
    "apply_single_edit",
]
