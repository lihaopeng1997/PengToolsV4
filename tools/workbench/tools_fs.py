# -*- coding: utf-8 -*-
"""Workspace filesystem tools (list, find, read, search, write, edit, multi_edit, delete)."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import time as _time
from typing import Any

from .edit_engine import apply_multi_edit, apply_single_edit
from .sandbox import (
    DOCUMENT_EXTENSIONS,
    IGNORED_DIR_NAMES,
    IMAGE_EXTENSIONS,
    MAX_FILE_SIZE,
    MAX_READ_FILE_CHARS,
    WHITELIST_EXTENSIONS,
    _commit_file_bytes,
    _encode_text_for_format,
    _file_fingerprint,
    _is_sensitive_credential_file,
    _newline_sequence,
    _normalize_newlines,
    _normalize_workspace_relative_path,
    _quarantine_and_delete_file,
    validate_path,
)

_MAX_LIST_DIR_ENTRIES = 120


def _list_dir_impl(relative_path: str, workspace_dir: str, max_depth: int = 1) -> dict:
    normalized = _normalize_workspace_relative_path(relative_path, workspace_dir, allow_root_slash=True)
    path_arg = normalized if normalized else '.'
    ok, resolved, err = validate_path(path_arg, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}

    if not os.path.isdir(resolved):
        return {'ok': False, 'error': f'不是目录: {relative_path}'}

    try:
        depth_limit = max(1, min(3, int(max_depth)))
    except (TypeError, ValueError):
        depth_limit = 1

    if depth_limit == 1:
        try:
            entries = os.listdir(resolved)
        except OSError as e:
            return {'ok': False, 'error': f'无法列目录: {e}'}

        result = []
        for name in sorted(entries):
            if name in IGNORED_DIR_NAMES or name.startswith('.'):
                continue
            full = os.path.join(resolved, name)
            safe, _, _ = validate_path(os.path.relpath(full, workspace_dir), workspace_dir)
            if not safe:
                continue
            is_dir = os.path.isdir(full)
            ext = os.path.splitext(name)[1].lower()
            if not is_dir and ext not in WHITELIST_EXTENSIONS:
                continue
            result.append({'name': name, 'type': 'dir' if is_dir else 'file'})
        return {'ok': True, 'entries': result}

    result = []
    truncated = False

    def _walk(cur_dir: str, depth: int) -> None:
        nonlocal truncated
        if truncated or depth > depth_limit:
            return
        try:
            names = sorted(os.listdir(cur_dir))
        except OSError:
            return
        for name in names:
            if name in IGNORED_DIR_NAMES or name.startswith('.'):
                continue
            full = os.path.join(cur_dir, name)
            rel_from_ws = os.path.relpath(full, workspace_dir)
            safe, _, _ = validate_path(rel_from_ws, workspace_dir)
            if not safe:
                continue
            is_dir = os.path.isdir(full)
            ext = os.path.splitext(name)[1].lower()
            if not is_dir and ext not in WHITELIST_EXTENSIONS:
                continue
            if len(result) >= _MAX_LIST_DIR_ENTRIES:
                truncated = True
                return
            result.append({
                'name': rel_from_ws.replace('\\', '/'),
                'type': 'dir' if is_dir else 'file',
            })
            if is_dir and depth < depth_limit:
                _walk(full, depth + 1)
                if truncated:
                    return

    _walk(resolved, 1)
    return {'ok': True, 'entries': result, 'truncated': truncated}


def _find_files_impl(
    pattern: str,
    workspace_dir: str,
    relative_path: str = '',
    max_results: int = 60,
    *,
    cancel_cb=None,
) -> dict:
    """按文件名关键字或 glob 通配符在工作区内递归查找受控文本/代码/图片文件。"""
    raw_pattern = str(pattern or '').strip()
    if not raw_pattern:
        return {'ok': False, 'error': '查找模式 pattern 不能为空'}
    normalized = _normalize_workspace_relative_path(relative_path, workspace_dir, allow_root_slash=True)
    path_arg = normalized if normalized else '.'
    ok, resolved, err = validate_path(path_arg, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}
    if not os.path.isdir(resolved):
        return {'ok': False, 'error': f'不是目录: {relative_path}'}

    try:
        limit = max(1, min(100, int(max_results)))
    except (TypeError, ValueError):
        limit = 60

    pat_lower = raw_pattern.replace('\\', '/').lower()
    has_glob = any(ch in pat_lower for ch in ('*', '?', '['))
    matches: list[str] = []
    truncated = False
    try:
        for root, dirs, files in os.walk(resolved):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in IGNORED_DIR_NAMES)
            if cancel_cb and cancel_cb():
                return {'ok': False, 'code': 'CANCELLED', 'error': '查找已取消'}
            relative_root = os.path.relpath(root, workspace_dir)
            for fname in sorted(files):
                if cancel_cb and cancel_cb():
                    return {'ok': False, 'code': 'CANCELLED', 'error': '查找已取消'}
                if fname.startswith('.'):
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext not in WHITELIST_EXTENSIONS:
                    continue
                rel = fname if relative_root == '.' else os.path.join(relative_root, fname)
                rel_posix = rel.replace('\\', '/')
                fname_lower = fname.lower()
                rel_lower = rel_posix.lower()
                matched = (
                    fnmatch.fnmatch(fname_lower, pat_lower) or fnmatch.fnmatch(rel_lower, pat_lower)
                    if has_glob else
                    (pat_lower in fname_lower or pat_lower in rel_lower)
                )
                if matched:
                    # Resolve only actual matches; every returned path still goes through the sandbox.
                    safe, full, _ = validate_path(rel, workspace_dir)
                    if not safe or _is_sensitive_credential_file(rel, full):
                        continue
                    if len(matches) >= limit:
                        truncated = True
                        break
                    matches.append(rel_posix)
            if truncated:
                break
    except OSError as exc:
        return {'ok': False, 'error': f'查找文件失败: {exc}'}
    return {
        'ok': True,
        'matches': matches,
        'data': matches,
        'truncated': truncated,
    }


def _read_complete_file_impl(
    relative_path: str,
    workspace_dir: str,
    *,
    include_raw: bool = False,
    allow_documents: bool = False,
) -> dict:
    """Read a complete supported text file for review or compare operations."""
    ok, resolved, err = validate_path(relative_path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}

    if _is_sensitive_credential_file(relative_path, resolved):
        return {
            'ok': False,
            'code': 'POLICY_DENIED',
            'error': '禁止读写敏感凭据或密钥文件，请在本地手动维护',
        }

    if not os.path.isfile(resolved):
        return {'ok': False, 'error': f'不是文件: {relative_path}'}

    if allow_documents and not include_raw:
        from tools.document_reader import is_document_file, read_document_file
        if is_document_file(resolved):
            extracted = read_document_file(resolved)
            if not extracted.get('ok'):
                return {
                    'ok': False,
                    'success': False,
                    'tool': 'read_file',
                    'error': extracted.get('error') or '文档提取失败',
                    'data': None,
                }
            content = _normalize_newlines(str(extracted.get('content') or ''))
            return {
                'ok': True,
                'success': True,
                'tool': 'read_file',
                'path': relative_path,
                'size': int(extracted.get('size') or 0),
                'sha256': str(extracted.get('sha256') or ''),
                'content': content,
                'data': content,
                'total_chars': len(content),
                'document_format': extracted.get('format') or '',
                'document_truncated': bool(extracted.get('truncated')),
                'encoding': 'document-extract',
                'newline': '\n',
                '_source_text': content,
                'error': '',
            }

    try:
        size = os.path.getsize(resolved)
    except OSError:
        return {'ok': False, 'error': '无法获取文件大小'}

    if size > MAX_FILE_SIZE:
        return {'ok': False, 'error': f'文件超过 {MAX_FILE_SIZE // 1024}KB 限制，拒绝读取'}

    try:
        with open(resolved, 'rb') as f:
            raw = f.read(MAX_FILE_SIZE + 1)
            if len(raw) > MAX_FILE_SIZE:
                return {'ok': False, 'error': '文件超过读取限制'}
    except OSError as e:
        return {'ok': False, 'success': False, 'tool': 'read_file', 'error': f'读取失败: {e}', 'data': None}

    from tools.text_file_codec import decode_text_bytes
    decoded = decode_text_bytes(raw, filename=relative_path, max_size=MAX_FILE_SIZE)
    if not decoded.get('ok') or decoded.get('binary'):
        return {
            'ok': False,
            'success': False,
            'tool': 'read_file',
            'error': decoded.get('error') or '文件包含二进制内容或未知编码，无法作为文本读取',
            'data': None,
        }

    source_text = str(decoded.get('text', ''))
    content = _normalize_newlines(source_text)
    return {
        'ok': True,
        'success': True,
        'tool': 'read_file',
        'path': relative_path,
        'size': size,
        'sha256': hashlib.sha256(raw).hexdigest(),
        **({'_raw': raw} if include_raw else {}),
        'content': content,
        'data': content,
        'total_chars': len(content),
        'encoding': decoded.get('encoding') or 'utf-8',
        'newline': _newline_sequence(source_text),
        '_source_text': source_text,
        'error': '',
    }


def _read_file_impl(
    relative_path: str,
    workspace_dir: str,
    start_offset: int = 0,
    char_count: int = MAX_READ_FILE_CHARS,
    start_line: int | None = None,
    end_line: int | None = None,
) -> dict:
    """Read a bounded, resumable character slice or 1-based line range."""
    try:
        offset = max(0, int(start_offset))
        requested = int(char_count)
    except (TypeError, ValueError, OverflowError):
        return {'ok': False, 'error': 'start_offset/char_count 参数无效'}
    if requested < 1:
        return {'ok': False, 'error': 'char_count 必须大于 0'}
    limit = min(requested, MAX_READ_FILE_CHARS)
    use_lines = start_line is not None or end_line is not None
    if use_lines:
        try:
            s_line = 1 if start_line is None else int(start_line)
            e_line = None if end_line is None else int(end_line)
        except (TypeError, ValueError, OverflowError):
            return {'ok': False, 'error': 'start_line/end_line 参数无效'}
        if s_line < 1:
            return {'ok': False, 'error': 'start_line 必须大于等于 1'}
        if e_line is not None and e_line < s_line:
            return {'ok': False, 'error': 'end_line 不能小于 start_line'}
    from tools.agent_diag import log_agent_event
    started = _time.perf_counter()
    log_agent_event('read_file_start', offset=offset, char_count=limit, start_line=start_line, end_line=end_line)
    full = _read_complete_file_impl(relative_path, workspace_dir, allow_documents=True)
    log_agent_event(
        'read_file_end',
        elapsed_ms=int((_time.perf_counter() - started) * 1000),
        ok=bool(full.get('ok')),
        total_chars=len(str(full.get('content') or '')),
    )
    if not full.get('ok'):
        return full
    content = str(full.get('content') or '')
    all_lines = content.splitlines()
    total_lines = len(all_lines)
    public_full = {key: value for key, value in full.items()
                   if key not in {'encoding', 'newline', '_source_text'}}

    if use_lines:
        if total_lines == 0:
            return {
                **public_full,
                'content': '',
                'data': '',
                'start_line': 1,
                'end_line': 0,
                'total_lines': 0,
                'truncated': False,
                'next_line': None,
            }
        if s_line > total_lines:
            return {
                'ok': False,
                'error': f'start_line ({s_line}) 超过文件总行数 ({total_lines})',
                'total_lines': total_lines,
            }
        target_end = min(total_lines, e_line if e_line is not None else total_lines)
        numbered: list[str] = []
        acc_chars = 0
        last_line = s_line - 1
        hit_char_cap = False
        for lineno in range(s_line, target_end + 1):
            formatted = f'{lineno}: {all_lines[lineno - 1]}'
            added_len = len(formatted) + (1 if numbered else 0)
            if not numbered and added_len > limit:
                offset = sum(len(part) for part in content.splitlines(keepends=True)[:lineno - 1])
                return {
                    'ok': False, 'code': 'LINE_TOO_LONG', 'start_offset': offset,
                    'error': f'第 {lineno} 行超过字符预算，请改用 start_offset={offset} 和 char_count 分段读取。',
                }
            if numbered and acc_chars + added_len > limit:
                hit_char_cap = True
                break
            numbered.append(formatted)
            acc_chars += added_len
            last_line = lineno
        page = '\n'.join(numbered)
        truncated = hit_char_cap or last_line < total_lines
        return {
            **public_full,
            'content': page,
            'data': page,
            'start_line': s_line,
            'end_line': last_line,
            'total_lines': total_lines,
            'char_count': len(page),
            'truncated': truncated,
            'next_line': (last_line + 1) if last_line < total_lines else None,
        }

    if offset > len(content):
        return {'ok': False, 'error': 'start_offset 超过文件长度', 'total_chars': len(content)}
    end = min(len(content), offset + limit)
    page = content[offset:end]
    truncated = end < len(content)
    return {
        **public_full,
        'content': page,
        'data': page,
        'start_offset': offset,
        'char_count': len(page),
        'total_lines': total_lines,
        'truncated': truncated,
        'next_offset': end if truncated else None,
    }


def _search_files(workspace_dir, file_pattern, cancel_cb, *, extensions=None):
    """Share glob matching, path validation and credential exclusions across search modes."""
    glob = str(file_pattern or '').replace('\\', '/').lower()
    if glob.startswith('./'):
        glob = glob[2:]
    match_path = '/' in glob
    for root, dirs, files in os.walk(workspace_dir):
        if cancel_cb and cancel_cb():
            raise InterruptedError
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in IGNORED_DIR_NAMES
                         and not os.path.isjunction(os.path.join(root, d)))
        relative_root = os.path.relpath(root, workspace_dir)
        for fname in sorted(files):
            if cancel_cb and cancel_cb():
                raise InterruptedError
            ext = os.path.splitext(fname)[1].lower()
            if extensions is not None and (ext not in extensions or fname.startswith('.')):
                continue
            if ext in DOCUMENT_EXTENSIONS or ext in IMAGE_EXTENSIONS:
                continue
            if ext not in WHITELIST_EXTENSIONS and not fname.startswith('.'):
                continue
            rel = fname if relative_root == '.' else os.path.join(relative_root, fname)
            subject = rel.replace('\\', '/') if match_path else fname
            if glob and not fnmatch.fnmatchcase(subject.lower(), glob):
                if not (glob.startswith('**/') and fnmatch.fnmatchcase(subject.lower(), glob[3:])):
                    continue
            safe, path, _ = validate_path(rel, workspace_dir)
            if safe and not _is_sensitive_credential_file(rel, path):
                yield rel, path


def _search_code_impl(
    pattern: str,
    workspace_dir: str,
    file_pattern: str = '',
    *,
    mode: str = 'text',
    symbol_index=None,
    offload_store=None,
    cancel_cb=None,
    conv_id: str = '',
    call_id: str = '',
) -> dict:
    """在工作文件夹内递归搜索含 pattern 的文本文件行（超长单行截断，超 24KB 自动落盘外部化）。"""
    if not pattern:
        return {'ok': False, 'error': '搜索关键字不能为空'}

    if mode != 'text':
        from .symbol_index import EXTENSIONS, SymbolIndex
        index = symbol_index if symbol_index is not None else SymbolIndex()
        candidates = _search_files(workspace_dir, file_pattern, cancel_cb, extensions=EXTENSIONS)
        try:
            return index.search(pattern, mode, candidates, cancel_cb)
        except InterruptedError:
            return {'ok': False, 'code': 'CANCELLED', 'error': '搜索已取消'}

    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return {'ok': False, 'error': f'正则表达式错误: {e}'}

    from tools.agent_core.output_offload import (
        MAX_SINGLE_LINE_CHARS,
        OFFLOAD_THRESHOLD_BYTES,
        truncate_long_lines,
    )
    from tools.text_file_codec import decode_text_bytes, MAX_SEARCH_TEXT_FILE_SIZE

    results = []
    raw_lines_for_offload: list[str] = []
    raw_bytes_total = 0
    truncated_line_count = 0
    limit_reached = False
    try:
        for rel_candidate, resolved_candidate in _search_files(workspace_dir, file_pattern, cancel_cb):
            try:
                size = os.path.getsize(resolved_candidate)
                if size > MAX_SEARCH_TEXT_FILE_SIZE:
                    continue
                with open(resolved_candidate, 'rb') as bf:
                    raw = bf.read(size + 1)
                if len(raw) != size:
                    continue
                decoded = decode_text_bytes(raw, filename=os.path.basename(rel_candidate), max_size=MAX_SEARCH_TEXT_FILE_SIZE)
                if not decoded.get('ok') or decoded.get('binary'):
                    continue
                text = decoded.get('text', '')
                for lineno, line in enumerate(text.splitlines(), 1):
                    if lineno % 128 == 0 and cancel_cb and cancel_cb():
                        return {'ok': False, 'code': 'CANCELLED', 'error': '搜索已取消'}
                    if regex.search(line):
                        if len(results) >= 200:
                            limit_reached = True
                            break
                        raw_entry = f'{rel_candidate}:{lineno}: {line}'
                        raw_bytes_total += len(raw_entry.encode('utf-8', errors='ignore')) + 1
                        raw_lines_for_offload.append(raw_entry)
                        capped_line, did_trunc = truncate_long_lines(
                            line, max_line_chars=MAX_SINGLE_LINE_CHARS,
                        )
                        truncated_line_count += did_trunc
                        results.append({
                            'file': rel_candidate,
                            'line': lineno,
                            'text': capped_line,
                        })
                if limit_reached:
                    break
            except OSError:
                continue
    except InterruptedError:
        return {'ok': False, 'code': 'CANCELLED', 'error': '搜索已取消'}
    except OSError as e:
        return {'ok': False, 'error': f'搜索失败: {e}'}

    payload: dict[str, Any] = {
        'ok': True,
        'pattern': pattern,
        'matches': results,
        'truncated': limit_reached or bool(truncated_line_count),
    }
    if truncated_line_count:
        payload['truncated_lines'] = truncated_line_count
    if raw_bytes_total > OFFLOAD_THRESHOLD_BYTES:
        raw_blob = '\n'.join(raw_lines_for_offload)
        if offload_store is not None:
            off = offload_store.process_output(
                raw_blob,
                conv_id=conv_id or 'workbench',
                call_id=call_id or 'search_code',
                tool_name='search_code',
            )
            payload['offloaded'] = off.offloaded
            payload['offload_path'] = off.offload_path
            payload['truncated'] = True
            # Keep compact bounded preview so serialized tool result stays < 24KB
            bounded_matches = []
            acc_bytes = 0
            for item in results[:200]:
                item_bytes = len(str(item.get('text') or '').encode('utf-8', errors='ignore')) + 80
                if acc_bytes + item_bytes > 16 * 1024:
                    break
                bounded_matches.append(item)
                acc_bytes += item_bytes
            payload['matches'] = bounded_matches
            payload['output'] = off.text
        else:
            payload['_raw_offload_text'] = raw_blob
    return payload


def _write_file_impl(
    relative_path: str,
    content: str,
    workspace_dir: str,
    *,
    expected_fingerprint: tuple[bool, str] | None = None,
    prepared_bytes: bytes | None = None,
    append: bool = False,
    cancel_cb=None,
    checkpoint=None,
    pre_commit_hook=None,
) -> dict:
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未写入文件'}
    ok, resolved, err = validate_path(relative_path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}

    try:
        existed, current_fingerprint = _file_fingerprint(resolved)
    except OSError:
        return {'ok': False, 'error': '无法验证目标文件状态'}
    if expected_fingerprint is not None and (existed, current_fingerprint) != expected_fingerprint:
        return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未写入文件'}
    try:
        output = prepared_bytes if prepared_bytes is not None else _encode_text_for_format(
            content, 'utf-8', os.linesep,
        )
        if append and existed:
            with open(resolved, 'rb') as stream:
                original = stream.read(MAX_FILE_SIZE + 1)
            if len(original) + len(output) > MAX_FILE_SIZE:
                return {'ok': False, 'error': f'追加后文件超过 {MAX_FILE_SIZE // 1024}KB 限制'}
            if hashlib.sha256(original).hexdigest() != current_fingerprint:
                return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
            output = original + output
    except FileNotFoundError as e:
        if existed:
            return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
        return {'ok': False, 'error': f'写入失败: {type(e).__name__}'}
    except (OSError, UnicodeError, LookupError) as e:
        return {'ok': False, 'error': f'写入失败: {type(e).__name__}'}

    after_sha = hashlib.sha256(output).hexdigest()
    if checkpoint is not None:
        receipt = checkpoint.prepare_before_mutation(
            relative_path,
            resolved,
            planned_after_sha256=after_sha,
            operation='modify' if existed else 'create',
        )
        if not receipt.ok:
            return {'ok': False, 'code': receipt.code, 'error': receipt.error}

    committed = _commit_file_bytes(
        resolved,
        output,
        (existed, current_fingerprint),
        cancel_cb,
        workspace_dir=workspace_dir,
        pre_commit_hook=pre_commit_hook,
    )
    if not committed['ok']:
        if checkpoint is not None and hasattr(checkpoint, 'abort_pending_mutation'):
            checkpoint.abort_pending_mutation(relative_path)
        return committed

    recovery_degraded = False
    recovery_warning = ''
    if checkpoint is not None:
        ok_after, after_err = checkpoint.record_after_mutation(relative_path, after_sha256=after_sha)
        if not ok_after:
            recovery_degraded = True
            recovery_warning = f'文件已提交，但撤回清单更新失败（{after_err}），本文件恢复能力受损，请勿重试。'

    res_payload = {
        'ok': True,
        'path': relative_path,
        'existed': existed,
        'size': len(content),
        'action': ('追加' if append else '覆盖') if existed else '创建',
        'before_sha256': current_fingerprint if existed else None,
        'after_sha256': after_sha,
        'precondition_sha256': expected_fingerprint[1] if expected_fingerprint and expected_fingerprint[0] else None,
    }
    if recovery_degraded:
        res_payload['recovery_degraded'] = True
        res_payload['recovery_warning'] = recovery_warning
    return res_payload


def _edit_file_impl(
    relative_path: str,
    old_str: str,
    new_str: str,
    workspace_dir: str,
    *,
    expected_fingerprint: tuple[bool, str] | None = None,
    cancel_cb=None,
    checkpoint=None,
    pre_commit_hook=None,
) -> dict:
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未编辑文件'}
    ok, resolved, err = validate_path(relative_path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}

    if _is_sensitive_credential_file(relative_path, resolved):
        return {
            'ok': False,
            'code': 'POLICY_DENIED',
            'error': '禁止读写敏感凭据或密钥文件，请在本地手动维护',
        }

    if not os.path.isfile(resolved):
        if expected_fingerprint and expected_fingerprint[0]:
            return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
        return {'ok': False, 'error': f'文件不存在: {relative_path}'}

    try:
        with open(resolved, 'rb') as f:
            raw = f.read(MAX_FILE_SIZE + 1)
    except FileNotFoundError:
        return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
    except OSError:
        return {'ok': False, 'error': '无法读取目标文本文件'}
    current_fingerprint = (True, hashlib.sha256(raw).hexdigest())
    if expected_fingerprint is not None and current_fingerprint != expected_fingerprint:
        return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}

    from tools.text_file_codec import decode_text_bytes
    decoded = decode_text_bytes(raw, filename=relative_path, max_size=MAX_FILE_SIZE)
    if not decoded.get('ok') or decoded.get('binary'):
        return {'ok': False, 'error': '无法安全解码目标文本文件，拒绝编辑'}
    source_text = str(decoded.get('text') or '')
    newline = _newline_sequence(source_text)
    attempt = apply_single_edit(source_text, old_str, new_str, newline, path=relative_path)
    if not attempt.ok:
        out: dict[str, Any] = {'ok': False, 'error': attempt.error}
        if attempt.nearest_candidates:
            out['nearest_candidates'] = list(attempt.nearest_candidates)
        return out

    try:
        output = attempt.updated_source.encode(str(decoded.get('encoding') or 'utf-8'), errors='strict')
    except (UnicodeError, LookupError):
        return {'ok': False, 'error': '编辑内容无法用原文件编码安全保存'}

    after_sha = hashlib.sha256(output).hexdigest()
    if checkpoint is not None:
        receipt = checkpoint.prepare_before_mutation(
            relative_path,
            resolved,
            planned_after_sha256=after_sha,
            operation='modify',
        )
        if not receipt.ok:
            return {'ok': False, 'code': receipt.code, 'error': receipt.error}

    committed = _commit_file_bytes(
        resolved,
        output,
        current_fingerprint,
        cancel_cb,
        workspace_dir=workspace_dir,
        pre_commit_hook=pre_commit_hook,
    )
    if not committed['ok']:
        if checkpoint is not None and hasattr(checkpoint, 'abort_pending_mutation'):
            checkpoint.abort_pending_mutation(relative_path)
        return committed

    recovery_degraded = False
    recovery_warning = ''
    if checkpoint is not None:
        ok_after, after_err = checkpoint.record_after_mutation(relative_path, after_sha256=after_sha)
        if not ok_after:
            recovery_degraded = True
            recovery_warning = f'文件已提交，但撤回清单更新失败（{after_err}），本文件恢复能力受损，请勿重试。'

    res_payload = {
        'ok': True,
        'path': relative_path,
        'replaced': True,
        'match_stage': attempt.stage.value if attempt.stage else 'exact',
        'before_sha256': current_fingerprint[1],
        'after_sha256': after_sha,
        'precondition_sha256': expected_fingerprint[1] if expected_fingerprint and expected_fingerprint[0] else None,
    }
    if recovery_degraded:
        res_payload['recovery_degraded'] = True
        res_payload['recovery_warning'] = recovery_warning
    return res_payload


def _multi_edit_impl(
    relative_path: str,
    edits: list[dict],
    workspace_dir: str,
    *,
    expected_fingerprint: tuple[bool, str] | None = None,
    cancel_cb=None,
    checkpoint=None,
    pre_commit_hook=None,
) -> dict:
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未编辑文件'}
    ok, resolved, err = validate_path(relative_path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}
    if _is_sensitive_credential_file(relative_path, resolved):
        return {
            'ok': False,
            'code': 'POLICY_DENIED',
            'error': '禁止读写敏感凭据或密钥文件，请在本地手动维护',
        }
    if not os.path.isfile(resolved):
        if expected_fingerprint and expected_fingerprint[0]:
            return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
        return {'ok': False, 'error': f'文件不存在: {relative_path}'}

    try:
        with open(resolved, 'rb') as f:
            raw = f.read(MAX_FILE_SIZE + 1)
    except FileNotFoundError:
        return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
    except OSError:
        return {'ok': False, 'error': '无法读取目标文本文件'}
    current_fingerprint = (True, hashlib.sha256(raw).hexdigest())
    if expected_fingerprint is not None and current_fingerprint != expected_fingerprint:
        return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}

    from tools.text_file_codec import decode_text_bytes
    decoded = decode_text_bytes(raw, filename=relative_path, max_size=MAX_FILE_SIZE)
    if not decoded.get('ok') or decoded.get('binary'):
        return {'ok': False, 'error': '无法安全解码目标文本文件，拒绝编辑'}
    source_text = str(decoded.get('text') or '')
    newline = _newline_sequence(source_text)
    attempt = apply_multi_edit(source_text, edits, newline, path=relative_path)
    if not attempt.ok:
        out: dict[str, Any] = {'ok': False, 'error': attempt.error}
        if attempt.failed_index is not None:
            out['failed_index'] = attempt.failed_index
        if attempt.nearest_candidates:
            out['nearest_candidates'] = list(attempt.nearest_candidates)
        return out

    try:
        output = attempt.updated_source.encode(str(decoded.get('encoding') or 'utf-8'), errors='strict')
    except (UnicodeError, LookupError):
        return {'ok': False, 'error': '编辑内容无法用原文件编码安全保存'}

    after_sha = hashlib.sha256(output).hexdigest()
    if checkpoint is not None:
        receipt = checkpoint.prepare_before_mutation(
            relative_path,
            resolved,
            planned_after_sha256=after_sha,
            operation='modify',
        )
        if not receipt.ok:
            return {'ok': False, 'code': receipt.code, 'error': receipt.error}

    committed = _commit_file_bytes(
        resolved,
        output,
        current_fingerprint,
        cancel_cb,
        workspace_dir=workspace_dir,
        pre_commit_hook=pre_commit_hook,
    )
    if not committed['ok']:
        if checkpoint is not None and hasattr(checkpoint, 'abort_pending_mutation'):
            checkpoint.abort_pending_mutation(relative_path)
        return committed

    recovery_degraded = False
    recovery_warning = ''
    if checkpoint is not None:
        ok_after, after_err = checkpoint.record_after_mutation(relative_path, after_sha256=after_sha)
        if not ok_after:
            recovery_degraded = True
            recovery_warning = f'文件已提交，但撤回清单更新失败（{after_err}），本文件恢复能力受损，请勿重试。'

    res_payload = {
        'ok': True,
        'path': relative_path,
        'replaced': True,
        'edit_count': len(attempt.stages),
        'match_stages': [stage.value for stage in attempt.stages],
        'before_sha256': current_fingerprint[1],
        'after_sha256': after_sha,
        'precondition_sha256': expected_fingerprint[1] if expected_fingerprint and expected_fingerprint[0] else None,
    }
    if recovery_degraded:
        res_payload['recovery_degraded'] = True
        res_payload['recovery_warning'] = recovery_warning
    return res_payload


def _delete_file_impl(
    relative_path: str,
    workspace_dir: str,
    *,
    expected_fingerprint: tuple[bool, str] | None = None,
    cancel_cb=None,
    checkpoint=None,
    pre_commit_hook=None,
) -> dict:
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未删除文件'}
    ok, resolved, err = validate_path(relative_path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}

    if _is_sensitive_credential_file(relative_path, resolved):
        return {
            'ok': False,
            'code': 'POLICY_DENIED',
            'error': '禁止删除敏感凭据或密钥文件，请在本地手动维护',
        }

    if not os.path.exists(resolved):
        return {'ok': False, 'error': f'文件不存在: {relative_path}'}

    try:
        st_before = os.lstat(resolved)
        fingerprint = _file_fingerprint(resolved)
    except OSError:
        return {'ok': False, 'error': '无法验证目标文件状态'}
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        return {'ok': False, 'file_changed': True, 'error': '确认后文件已变化，拒绝删除'}
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未删除文件'}

    if checkpoint is not None:
        receipt = checkpoint.prepare_before_mutation(
            relative_path,
            resolved,
            planned_after_sha256=None,
            operation='delete',
        )
        if not receipt.ok:
            return {'ok': False, 'code': receipt.code, 'error': receipt.error}

    if callable(pre_commit_hook):
        pre_commit_hook()

    deleted = _quarantine_and_delete_file(
        relative_path,
        resolved,
        fingerprint[1],
        workspace_dir=workspace_dir,
        cancel_cb=cancel_cb,
        expected_stat=st_before,
    )
    if not deleted.get('ok'):
        if checkpoint is not None and hasattr(checkpoint, 'abort_pending_mutation'):
            checkpoint.abort_pending_mutation(relative_path)
        return deleted

    recovery_degraded = False
    recovery_warning = ''
    if checkpoint is not None:
        ok_after, after_err = checkpoint.record_after_mutation(relative_path, after_sha256=None)
        if not ok_after:
            recovery_degraded = True
            recovery_warning = f'文件已删除，但撤回清单更新失败（{after_err}），本文件恢复能力受损，请勿重试。'

    res_payload = {
        'ok': True, 'path': relative_path, 'existed': fingerprint[0],
        'before_sha256': fingerprint[1], 'after_sha256': None,
        'precondition_sha256': expected_fingerprint[1] if expected_fingerprint and expected_fingerprint[0] else None,
    }
    if recovery_degraded:
        res_payload['recovery_degraded'] = True
        res_payload['recovery_warning'] = recovery_warning
    return res_payload
