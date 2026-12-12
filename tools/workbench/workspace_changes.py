# -*- coding: utf-8 -*-
"""Workspace file-change collector and unified/side-by-side diff engine (pure Python, zero Qt).

Collects ground-truth workspace modifications from:
1. Agent shadow checkpoints (ShadowCheckpointManager unrestored runs for the workspace);
2. Git working-tree changes (read-only `git status` + `git show HEAD:<rel>`);
3. SVN working-copy changes (read-only `svn status` + `svn cat -r BASE`).

Produces line-level unified diff hunks, aligned side-by-side split rows,
character-level inline highlight spans, and exact +added/-removed line counts.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field

from tools.text_file_codec import decode_text_bytes
from tools.workbench.checkpoint import ShadowCheckpointManager, _default_checkpoints_root
from tools.workbench.sandbox import _is_within_workspace


_MAX_DIFF_FILE_BYTES = 1024 * 1024  # 1 MB ceiling for line-by-line diffing
_MAX_DIFF_LINES = 8000
_CONTEXT_LINES = 3
_VCS_TIMEOUT_SEC = 5.0
_IGNORED_SEGMENTS = frozenset({'.git', '.svn', 'node_modules', '__pycache__', '.venv', '.venv-build'})
_IMAGE_EXTS = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.ico', '.svg'})


@dataclass(frozen=True)
class DiffLine:
    """One rendered line in unified diff mode."""

    kind: str  # 'hunk' | 'context' | 'add' | 'del'
    old_lineno: int | None
    new_lineno: int | None
    text: str
    spans: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class SplitDiffRow:
    """One aligned row in side-by-side split diff mode."""

    old_lineno: int | None
    old_text: str
    old_kind: str  # 'context' | 'del' | 'empty' | 'hunk'
    old_spans: tuple[tuple[int, int], ...]
    new_lineno: int | None
    new_text: str
    new_kind: str  # 'context' | 'add' | 'empty' | 'hunk'
    new_spans: tuple[tuple[int, int], ...] = ()


@dataclass
class FileChangeEntry:
    """Complete change & diff record for one workspace file."""

    rel_path: str
    status: str  # 'M' | 'A' | 'D' | '?'
    source: str  # 'agent' | 'git' | 'svn' | 'agent+git' | 'agent+svn'
    added: int = 0
    removed: int = 0
    is_binary: bool = False
    is_image: bool = False
    truncated: bool = False
    before_size: int = 0
    after_size: int = 0
    diff_lines: list[DiffLine] = field(default_factory=list)
    split_rows: list[SplitDiffRow] = field(default_factory=list)
    unified_patch: str = ''
    run_id: str = ''
    updated_at: str = ''
    note: str = ''

    @property
    def is_agent_touched(self) -> bool:
        return 'agent' in self.source

    @property
    def display_name(self) -> str:
        return os.path.basename(self.rel_path.replace('\\', '/')) or self.rel_path

    @property
    def parent_dir(self) -> str:
        parent = os.path.dirname(self.rel_path.replace('\\', '/'))
        return parent if parent and parent != '.' else ''


@dataclass
class WorkspaceChangeSummary:
    """Snapshot of all detected changes in a bound workspace."""

    workspace_dir: str
    vcs_kind: str = ''  # '' | 'git' | 'svn'
    entries: list[FileChangeEntry] = field(default_factory=list)
    total_added: int = 0
    total_removed: int = 0
    agent_file_count: int = 0
    error: str = ''
    remaining_candidates: int = 0


def _norm_rel(rel: str) -> str:
    path = str(rel or '').replace('\\', '/')
    while path.startswith('./'):
        path = path[2:]
    if os.path.splitdrive(path)[0] or path.startswith('/') or '..' in path.split('/'):
        return ''
    return path


def _is_ignored_rel(rel: str) -> bool:
    parts = [p for p in _norm_rel(rel).split('/') if p]
    return any(p in _IGNORED_SEGMENTS for p in parts)


def _inline_diff_spans(old_line: str, new_line: str) -> tuple[tuple[tuple[int, int], ...], tuple[tuple[int, int], ...]]:
    """Compute character highlight spans for a paired modified line."""
    if not old_line or not new_line or len(old_line) > 1200 or len(new_line) > 1200:
        return (), ()
    matcher = difflib.SequenceMatcher(None, old_line, new_line, autojunk=False)
    if matcher.ratio() < 0.25:
        return (), ()
    old_spans: list[tuple[int, int]] = []
    new_spans: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ('replace', 'delete') and i2 > i1:
            old_spans.append((i1, i2))
        if tag in ('replace', 'insert') and j2 > j1:
            new_spans.append((j1, j2))
    return tuple(old_spans), tuple(new_spans)


def compute_text_diff(
    before_text: str,
    after_text: str,
    *,
    rel_path: str = '',
    context_lines: int = _CONTEXT_LINES,
) -> tuple[int, int, list[DiffLine], list[SplitDiffRow], str, bool]:
    """Build unified DiffLines, aligned SplitDiffRows, unified patch text, and +/- counts."""
    old_lines = str(before_text or '').splitlines()
    new_lines = str(after_text or '').splitlines()
    truncated = False
    if len(old_lines) > _MAX_DIFF_LINES or len(new_lines) > _MAX_DIFF_LINES:
        old_lines = old_lines[:_MAX_DIFF_LINES]
        new_lines = new_lines[:_MAX_DIFF_LINES]
        truncated = True

    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    groups = list(matcher.get_grouped_opcodes(max(1, int(context_lines))))

    added = 0
    removed = 0
    diff_lines: list[DiffLine] = []
    split_rows: list[SplitDiffRow] = []

    for group in groups:
        first, last = group[0], group[-1]
        o_start = first[1] + 1
        o_count = last[2] - first[1]
        n_start = first[3] + 1
        n_count = last[4] - first[3]
        hunk_hdr = f'@@ -{o_start},{o_count} +{n_start},{n_count} @@'
        diff_lines.append(DiffLine('hunk', None, None, hunk_hdr))
        split_rows.append(SplitDiffRow(None, hunk_hdr, 'hunk', (), None, hunk_hdr, 'hunk', ()))

        for tag, i1, i2, j1, j2 in group:
            if tag == 'equal':
                for offset in range(i2 - i1):
                    line = old_lines[i1 + offset]
                    diff_lines.append(DiffLine('context', i1 + offset + 1, j1 + offset + 1, line))
                    split_rows.append(SplitDiffRow(
                        i1 + offset + 1, line, 'context', (),
                        j1 + offset + 1, line, 'context', (),
                    ))
            elif tag == 'delete':
                for idx in range(i1, i2):
                    removed += 1
                    line = old_lines[idx]
                    diff_lines.append(DiffLine('del', idx + 1, None, line))
                    split_rows.append(SplitDiffRow(idx + 1, line, 'del', (), None, '', 'empty', ()))
            elif tag == 'insert':
                for idx in range(j1, j2):
                    added += 1
                    line = new_lines[idx]
                    diff_lines.append(DiffLine('add', None, idx + 1, line))
                    split_rows.append(SplitDiffRow(None, '', 'empty', (), idx + 1, line, 'add', ()))
            elif tag == 'replace':
                old_seg = old_lines[i1:i2]
                new_seg = new_lines[j1:j2]
                pair_count = min(len(old_seg), len(new_seg))
                old_span_map: list[tuple[tuple[int, int], ...]] = [()] * len(old_seg)
                new_span_map: list[tuple[tuple[int, int], ...]] = [()] * len(new_seg)
                for p in range(pair_count):
                    os_, ns_ = _inline_diff_spans(old_seg[p], new_seg[p])
                    old_span_map[p] = os_
                    new_span_map[p] = ns_

                for off, line in enumerate(old_seg):
                    removed += 1
                    diff_lines.append(DiffLine('del', i1 + off + 1, None, line, old_span_map[off]))
                for off, line in enumerate(new_seg):
                    added += 1
                    diff_lines.append(DiffLine('add', None, j1 + off + 1, line, new_span_map[off]))

                max_len = max(len(old_seg), len(new_seg))
                for off in range(max_len):
                    has_old = off < len(old_seg)
                    has_new = off < len(new_seg)
                    split_rows.append(SplitDiffRow(
                        (i1 + off + 1) if has_old else None,
                        old_seg[off] if has_old else '',
                        'del' if has_old else 'empty',
                        old_span_map[off] if has_old else (),
                        (j1 + off + 1) if has_new else None,
                        new_seg[off] if has_new else '',
                        'add' if has_new else 'empty',
                        new_span_map[off] if has_new else (),
                    ))

    patch_lines = list(difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f'a/{rel_path}' if rel_path else 'a/before',
        tofile=f'b/{rel_path}' if rel_path else 'b/after',
        lineterm='',
        n=max(1, int(context_lines)),
    ))
    unified_patch = '\n'.join(patch_lines)
    return added, removed, diff_lines, split_rows, unified_patch, truncated


def _read_bytes_safe(path: str) -> tuple[bytes | None, int, bool]:
    """Return (bytes_or_None_if_oversized, file_size, exists)."""
    if not path:
        return b'', 0, False
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return b'', 0, False
    except OSError:
        return None, 0, False
    if not stat.S_ISREG(info.st_mode):
        return b'', 0, False
    sz = info.st_size
    if sz > _MAX_DIFF_FILE_BYTES:
        return None, sz, True
    try:
        with open(path, 'rb') as f:
            raw = f.read(sz + 1)
            return (raw if len(raw) == sz else None), sz, True
    except OSError:
        return None, sz, True


def _decode_for_diff(raw: bytes | None, filename: str) -> tuple[str | None, bool]:
    """Decode raw bytes to text for diffing. Returns (text_or_None, is_binary)."""
    if raw is None:
        return None, True
    if not raw:
        return '', False
    ext = os.path.splitext(filename)[1].lower()
    if ext in _IMAGE_EXTS or ext in {'.docx', '.xlsx', '.xlsm', '.xls', '.pptx', '.pdf', '.zip', '.jar', '.exe', '.dll', '.pyc'}:
        return None, True
    res = decode_text_bytes(raw, filename=filename)
    if not res.get('ok') or res.get('binary'):
        return None, True
    return str(res.get('text') or ''), False


def build_file_change_entry(
    rel_path: str,
    *,
    status: str,
    source: str,
    before_bytes: bytes | None,
    before_size: int,
    after_bytes: bytes | None,
    after_size: int,
    run_id: str = '',
    updated_at: str = '',
) -> FileChangeEntry:
    """Build a FileChangeEntry from before/after bytes, handling binary/image/large files cleanly."""
    norm = _norm_rel(rel_path)
    ext = os.path.splitext(norm)[1].lower()
    is_image = ext in _IMAGE_EXTS

    if before_bytes is None or after_bytes is None:
        return FileChangeEntry(
            rel_path=norm,
            status=status,
            source=source,
            is_binary=True,
            is_image=is_image,
            before_size=before_size,
            after_size=after_size,
            run_id=run_id,
            updated_at=updated_at,
            note=('文件超过 1 MB，已略过逐行差异展示'
                  if max(before_size, after_size) > _MAX_DIFF_FILE_BYTES else '无法读取完整文件，已略过逐行差异展示'),
        )

    before_text, b_bin = _decode_for_diff(before_bytes, norm)
    after_text, a_bin = _decode_for_diff(after_bytes, norm)
    if b_bin or a_bin or before_text is None or after_text is None:
        return FileChangeEntry(
            rel_path=norm,
            status=status,
            source=source,
            is_binary=True,
            is_image=is_image,
            before_size=before_size,
            after_size=after_size,
            run_id=run_id,
            updated_at=updated_at,
            note='图片文件' if is_image else '二进制/Office 文档',
        )

    added, removed, diff_lines, split_rows, patch, truncated = compute_text_diff(
        before_text, after_text, rel_path=norm,
    )
    return FileChangeEntry(
        rel_path=norm,
        status=status,
        source=source,
        added=added,
        removed=removed,
        is_binary=False,
        is_image=is_image,
        truncated=truncated,
        before_size=before_size,
        after_size=after_size,
        diff_lines=diff_lines,
        split_rows=split_rows,
        unified_patch=patch,
        run_id=run_id,
        updated_at=updated_at,
        note='文件行数较多，仅展示前 8000 行差异' if truncated else '',
    )


def _read_run_manifest(root: str, rid: str, workspace_dir: str) -> dict:
    """Never attribute a checkpoint from another workspace to this conversation."""
    if not rid or len(rid) > 64 or not all(ch.isalnum() or ch in '-_' for ch in rid):
        return {}
    path = os.path.join(root, rid, 'manifest.json')
    if not _is_within_workspace(path, root):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or data.get('run_id') != rid or not isinstance(data.get('entries'), list):
            return {}
        bound = data.get('workspace_dir')
        if not bound or os.path.normcase(os.path.realpath(bound)) != os.path.normcase(os.path.realpath(workspace_dir)):
            return {}
    except (OSError, ValueError, TypeError):
        return {}
    return data


def _collect_checkpoint_changes(
    workspace_dir: str,
    *,
    checkpoint_root: str | None = None,
) -> dict[str, dict]:
    """Read unrestored Agent shadow checkpoints for ``workspace_dir``.

    When multiple runs touched the same file, uses the OLDEST unrestored run's
    original backup as `before` and the NEWEST run's `run_id` for rollback, so
    the user sees the cumulative net change against pre-Agent disk state.
    """
    runs = ShadowCheckpointManager.list_workspace_runs(
        workspace_dir,
        checkpoint_root=checkpoint_root,
        include_restored=False,
    )
    if not runs:
        return {}
    root = os.path.abspath(checkpoint_root or _default_checkpoints_root())
    # Iterate oldest -> newest so first occurrence captures earliest pre-Agent backup
    # while latest occurrence updates run_id / updated_at.
    per_file: dict[str, dict] = {}
    for run in reversed(runs):
        rid = str(run.get('run_id') or '')
        run_dir = os.path.join(root, rid)
        data = _read_run_manifest(root, rid, workspace_dir)
        if not data:
            continue
        updated_at = str(data.get('updated_at') or run.get('updated_at') or '')
        for item in data.get('entries') or ():
            if not isinstance(item, dict) or item.get('restored'):
                continue
            rel = _norm_rel(item.get('rel_path') or '')
            if not rel or _is_ignored_rel(rel):
                continue
            key = os.path.normcase(rel)
            existed = bool(item.get('existed'))
            backup_name = str(item.get('backup_file') or '')
            backup_path = os.path.join(run_dir, backup_name) if (existed and backup_name) else ''
            if existed and (not backup_path or not _is_within_workspace(backup_path, run_dir)):
                continue
            if key not in per_file:
                per_file[key] = {
                    'rel_path': rel,
                    'existed': existed,
                    'backup_path': backup_path,
                    'run_id': rid,
                    'updated_at': updated_at,
                }
            else:
                per_file[key]['run_id'] = rid
                per_file[key]['updated_at'] = updated_at
    return per_file


def _run_readonly_cmd(args: list[str], cwd: str, *, stdin: bytes | None = None) -> tuple[int, bytes]:
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_VCS_TIMEOUT_SEC,
            creationflags=creationflags,
        )
        return proc.returncode, proc.stdout or b''
    except Exception:
        return -1, b''


def _detect_vcs_root(workspace_dir: str) -> tuple[str, str]:
    """Detect whether workspace_dir is inside a Git or SVN working copy."""
    cur = os.path.realpath(os.path.abspath(workspace_dir))
    for _ in range(12):
        if os.path.exists(os.path.join(cur, '.git')):
            return 'git', cur
        if os.path.isdir(os.path.join(cur, '.svn')):
            return 'svn', cur
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return '', ''


def _collect_git_changes(workspace_dir: str, git_root: str) -> dict[str, dict]:
    if not shutil.which('git'):
        return {}
    rc, out = _run_readonly_cmd(['git', 'status', '--porcelain=v1', '-z', '-uall', '--', '.'], workspace_dir)
    if rc != 0:
        return {}
    ws_real = os.path.realpath(os.path.abspath(workspace_dir))
    root_real = os.path.realpath(os.path.abspath(git_root))
    prefix_rel = os.path.relpath(ws_real, root_real).replace('\\', '/')
    if prefix_rel == '.':
        prefix_rel = ''
    results: dict[str, dict] = {}
    # In porcelain -z a rename is destination first, then a second NUL-delimited source.
    paths = iter(out.decode('utf-8', errors='replace').split('\0'))
    for raw_line in paths:
        if len(raw_line) < 4:
            continue
        xy = raw_line[:2]
        git_rel = _norm_rel(raw_line[3:])
        original = _norm_rel(next(paths, '')) if 'R' in xy or 'C' in xy else ''
        if prefix_rel and not git_rel.startswith(prefix_rel + '/'):
            continue
        if prefix_rel and not original.startswith(prefix_rel + '/'):
            original = ''
        rel = git_rel[len(prefix_rel) + 1:] if prefix_rel else git_rel
        if not rel or _is_ignored_rel(rel):
            continue
        if xy == '??' or 'A' in xy:
            status = 'A'
        elif 'D' in xy:
            status = 'D'
        else:
            status = 'M'
        results[os.path.normcase(rel)] = {
            'rel_path': rel,
            'git_rel': original or git_rel,
            'status': status,
            'vcs': 'git',
        }
    return results


def _git_head_batch(git_root: str, paths: list[str]) -> dict[str, tuple[bytes | None, int]]:
    """Request sizes first. Fetch small blobs together without buffering oversized files."""
    if not paths:
        return {}
    queries = b''.join(f'HEAD:{path}\n'.encode('utf-8') for path in paths)
    rc, out = _run_readonly_cmd(['git', 'cat-file', '--batch-check'], git_root, stdin=queries)
    if rc or len(out.splitlines()) != len(paths):
        return {}
    contents = {}
    blobs = []
    for path, header in zip(paths, out.splitlines()):
        fields = header.split()
        if len(fields) != 3 or fields[1] != b'blob' or not fields[2].isdigit():
            continue
        size = int(fields[2])
        if size > _MAX_DIFF_FILE_BYTES:
            contents[path] = (None, size)
        else:
            blobs.append((path, fields[0], size))
    if not blobs:
        return contents
    rc, raw = _run_readonly_cmd(['git', 'cat-file', '--batch'], git_root,
                                stdin=b''.join(oid + b'\n' for _, oid, _ in blobs))
    if rc:
        return contents
    offset = 0
    for path, oid, size in blobs:
        header = oid + b' blob ' + str(size).encode('ascii') + b'\n'
        if not raw.startswith(header, offset):
            break
        offset += len(header)
        end = offset + size
        if raw[end:end + 1] != b'\n':
            break
        contents[path] = (raw[offset:end], size)
        offset = end + 1
    return contents


def _find_svn_exe() -> str:
    try:
        from tools.svn_workspace import find_svn_executable
        found = find_svn_executable()
        if found:
            return found
    except Exception:
        pass
    return shutil.which('svn') or ''


def _collect_svn_changes(workspace_dir: str) -> dict[str, dict]:
    svn_exe = _find_svn_exe()
    if not svn_exe:
        return {}
    rc, out = _run_readonly_cmd([svn_exe, 'status', '--non-interactive'], workspace_dir)
    if rc != 0:
        return {}
    results: dict[str, dict] = {}
    for raw_line in out.decode('utf-8', errors='replace').splitlines():
        if len(raw_line) < 9:
            continue
        code = raw_line[0]
        if code not in ('M', 'A', 'D', 'R', '!', '?'):
            continue
        rel = _norm_rel(raw_line[8:].strip())
        if not rel or _is_ignored_rel(rel):
            continue
        full = os.path.join(workspace_dir, rel)
        if os.path.isdir(full):
            continue
        status = 'A' if code in ('A', '?') else ('D' if code in ('D', '!') else 'M')
        results[os.path.normcase(rel)] = {
            'rel_path': rel,
            'status': status,
            'vcs': 'svn',
            'svn_exe': svn_exe,
            'tracked': code != '?',
        }
    return results


def _svn_base_bytes(svn_exe: str, workspace_dir: str, rel: str) -> tuple[bytes | None, int]:
    rc, out = _run_readonly_cmd(
        [svn_exe, 'cat', '-r', 'BASE', '--non-interactive', rel],
        workspace_dir,
    )
    if rc != 0:
        return b'', 0
    if len(out) > _MAX_DIFF_FILE_BYTES:
        return None, len(out)
    return out, len(out)


def collect_workspace_changes(
    workspace_dir: str,
    *,
    checkpoint_root: str | None = None,
    include_vcs: bool = True,
    max_files: int = 80,
    select_rel: str = '',
    cancel_cb=None,
) -> WorkspaceChangeSummary:
    """Collect unified Agent checkpoint + Git/SVN file changes and diffs for ``workspace_dir``."""
    ws_dir = str(workspace_dir or '').strip()
    if not ws_dir or not os.path.isdir(ws_dir):
        return WorkspaceChangeSummary(workspace_dir=ws_dir)

    cp_map = _collect_checkpoint_changes(ws_dir, checkpoint_root=checkpoint_root)
    vcs_kind, vcs_root = _detect_vcs_root(ws_dir) if include_vcs else ('', '')
    vcs_map: dict[str, dict] = {}
    if vcs_kind == 'git' and vcs_root:
        vcs_map = _collect_git_changes(ws_dir, vcs_root)
    elif vcs_kind == 'svn':
        vcs_map = _collect_svn_changes(ws_dir)

    all_keys: list[str] = []
    # Agent-touched files come first (most relevant in Codex workflow), then VCS-only files
    for key in sorted(cp_map.keys(), key=lambda k: cp_map[k]['rel_path'].lower()):
        all_keys.append(key)
    for key in sorted(vcs_map.keys(), key=lambda k: vcs_map[k]['rel_path'].lower()):
        if key not in cp_map:
            all_keys.append(key)

    entries: list[FileChangeEntry] = []
    total_added = 0
    total_removed = 0
    agent_count = 0

    selected_key = os.path.normcase(_norm_rel(select_rel))
    if selected_key in all_keys:
        all_keys.remove(selected_key)
        all_keys.insert(0, selected_key)
    git_batch = {}
    remaining = 0
    limit = max(1, int(max_files))
    for index, key in enumerate(all_keys):
        if len(entries) >= limit or (cancel_cb and cancel_cb()):
            remaining = len(all_keys) - index
            break
        cp_info = cp_map.get(key)
        vcs_info = vcs_map.get(key)
        rel = (cp_info or vcs_info)['rel_path']
        full_path = os.path.join(ws_dir, rel)
        if not _is_within_workspace(full_path, ws_dir):
            continue
        after_bytes, after_size, after_exists = _read_bytes_safe(full_path)

        if cp_info is not None:
            source = f'agent+{vcs_info["vcs"]}' if vcs_info is not None else 'agent'
            existed = bool(cp_info.get('existed'))
            if existed:
                backup_path = cp_info.get('backup_path') or ''
                before_bytes, before_size, _b_exists = _read_bytes_safe(backup_path)
            else:
                before_bytes, before_size = b'', 0
            if not existed and not after_exists and vcs_info is None:
                continue
            if not existed and after_exists:
                status = 'A'
            elif existed and not after_exists:
                status = 'D'
            else:
                status = 'M'
            # Skip no-op entries where current file matches pre-Agent backup byte-for-byte
            if (
                existed
                and after_exists
                and before_bytes is not None
                and after_bytes is not None
                and before_bytes == after_bytes
                and vcs_info is None
            ):
                continue
            entry = build_file_change_entry(
                rel,
                status=status,
                source=source,
                before_bytes=before_bytes,
                before_size=before_size,
                after_bytes=after_bytes,
                after_size=after_size,
                run_id=str(cp_info.get('run_id') or ''),
                updated_at=str(cp_info.get('updated_at') or ''),
            )
            agent_count += 1
        else:
            assert vcs_info is not None
            source = vcs_info['vcs']
            status = vcs_info['status']
            if status == 'A':
                before_bytes, before_size = b'', 0
            elif source == 'git':
                git_rel = vcs_info['git_rel']
                if git_rel not in git_batch:
                    candidates = all_keys[index:index + min(12, limit - len(entries))]
                    paths = [vcs_map[k]['git_rel'] for k in candidates
                             if k not in cp_map and vcs_map[k]['status'] != 'A'
                             and '\n' not in vcs_map[k]['git_rel']]
                    git_batch = _git_head_batch(vcs_root, paths)
                before_bytes, before_size = git_batch.pop(git_rel, (None, 0))
            elif source == 'svn' and vcs_info.get('tracked'):
                before_bytes, before_size = _svn_base_bytes(vcs_info['svn_exe'], ws_dir, rel)
            else:
                before_bytes, before_size = b'', 0
            entry = build_file_change_entry(
                rel,
                status=status,
                source=source,
                before_bytes=before_bytes,
                before_size=before_size,
                after_bytes=after_bytes,
                after_size=after_size,
            )

        entries.append(entry)
        total_added += entry.added
        total_removed += entry.removed

    return WorkspaceChangeSummary(
        workspace_dir=ws_dir,
        vcs_kind=vcs_kind,
        entries=entries,
        total_added=total_added,
        total_removed=total_removed,
        agent_file_count=agent_count,
        remaining_candidates=remaining,
    )


def _count_changed_lines(rel: str, before: bytes | None, after: bytes | None, cache) -> tuple[int, int]:
    """Match compute_text_diff without constructing display rows, inline spans or patches."""
    if before is None or after is None or before == after:
        return 0, 0
    if cache is not None:
        # Cache digests and counts only. A same-size edit with preserved mtime must invalidate the result.
        key = (rel, hashlib.sha256(before).digest(), hashlib.sha256(after).digest())
        if key in cache:
            return cache[key]
    old, _ = _decode_for_diff(before, rel)
    new, _ = _decode_for_diff(after, rel)
    if old is None or new is None:
        return 0, 0
    left = old.splitlines()[:_MAX_DIFF_LINES]
    right = new.splitlines()[:_MAX_DIFF_LINES]
    matched = 0
    if left and right:
        matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
        matched = sum(block.size for block in matcher.get_matching_blocks())
    counts = len(right) - matched, len(left) - matched
    if cache is not None:
        if len(cache) >= 256:
            cache.pop(next(iter(cache)))
        cache[key] = counts
    return counts


def load_run_diff_stats(
    workspace_dir: str,
    run_id: str,
    *,
    checkpoint_root: str | None = None,
    cache: dict | None = None,
    cancel_cb=None,
) -> dict[str, tuple[str, int, int]]:
    """Return {normcase_rel: (status, added, removed)} for one Agent checkpoint run."""
    ws_dir = str(workspace_dir or '').strip()
    rid = str(run_id or '').strip()
    if not ws_dir or not rid:
        return {}
    root = os.path.abspath(checkpoint_root or _default_checkpoints_root())
    run_dir = os.path.join(root, rid)
    data = _read_run_manifest(root, rid, ws_dir)
    stats: dict[str, tuple[str, int, int]] = {}
    for item in data.get('entries') or ():
        if not isinstance(item, dict) or item.get('restored'):
            continue
        rel = _norm_rel(item.get('rel_path') or '')
        if not rel:
            continue
        if cancel_cb and cancel_cb():
            break
        existed = bool(item.get('existed'))
        full_path = os.path.join(ws_dir, rel)
        if not _is_within_workspace(full_path, ws_dir):
            continue
        before = b''
        if existed:
            backup = os.path.join(run_dir, str(item.get('backup_file') or ''))
            if not _is_within_workspace(backup, run_dir):
                continue
            before, _, found = _read_bytes_safe(backup)
            if not found:
                continue
        after, _, after_exists = _read_bytes_safe(full_path)
        status = 'A' if (not existed and after_exists) else ('D' if (existed and not after_exists) else 'M')
        added, removed = _count_changed_lines(rel, before, after, cache)
        stats[os.path.normcase(rel)] = (status, added, removed)
    return stats
