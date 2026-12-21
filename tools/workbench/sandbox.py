# -*- coding: utf-8 -*-
"""Workspace sandbox, path containment, atomic file I/O, and subprocess utilities."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

from tools.agent_core.auto_context import DEFAULT_CONTEXT_INPUT_BYTES

MAX_TOOL_ROUNDS = 120
MAX_TOOL_CALLS = 360
MAX_RUN_SECONDS = 7200
MAX_RUN_INPUT_CHARS = DEFAULT_CONTEXT_INPUT_BYTES * MAX_TOOL_ROUNDS

_BUDGET_REASON_TEXT = {
    'input_chars': '本次任务读取和往返的内容太多（累计发给模型的文字已到上限），先停在这里。',
    'bytes': '本次任务传输的数据量已到上限，先停在这里。',
    'model_turns': f'本次任务已连续思考 {MAX_TOOL_ROUNDS} 轮，先停在这里。',
    'tool_calls': f'本次任务已调用工具 {MAX_TOOL_CALLS} 次，先停在这里。',
    'queries': '本次任务的查询次数已到上限，先停在这里。',
    'output_tokens': '模型这次的回答长度已到上限，先停在这里。',
}
_BUDGET_NEXT_STEP = '已完成的步骤都保留着：发送「继续」可接着做，或把范围缩小到具体目录/文件再问。'

MAX_FILE_SIZE = 5 * 1024 * 1024
_WORKSPACE_FILE_CHANGES = frozenset({'write_file', 'edit_file', 'multi_edit', 'delete_file', 'create_ppt'})
MAX_READ_FILE_CHARS = 12_000
MAX_CONTEXT_INPUT_ESTIMATE = DEFAULT_CONTEXT_INPUT_BYTES
MAX_PUBLIC_REQUEST_BYTE_LIMIT = 10_000_000
TOOL_ID_PREFIX = 'call_'
INVALID_TOOL_ARGUMENTS = 'INVALID_TOOL_ARGUMENTS'
UNKNOWN_TOOL = 'UNKNOWN_TOOL'

DOCUMENT_EXTENSIONS = frozenset({'.xlsx', '.xlsm', '.xls', '.docx', '.doc', '.pptx', '.pdf'})
IMAGE_EXTENSIONS = frozenset({'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'})
WHITELIST_EXTENSIONS = frozenset(
    '.py .js .jsx .ts .tsx .vue .html .css .scss .less .md .json .txt .yml .yaml .xml '
    '.toml .ini .cfg .conf .csv .svg '
    '.sql .sh .bat .ps1 .rs .go .java .c .cpp .h .hpp .properties .gradle'.split()
) | DOCUMENT_EXTENSIONS | IMAGE_EXTENSIONS

MAX_IMAGE_FILE_SIZE = 6 * 1024 * 1024
MAX_INLINE_IMAGE_DATA_URL_BYTES = 256 * 1024
MAX_VISION_ATTACHMENT_BYTES = 3 * 1024 * 1024
MAX_VISION_ATTACHMENTS_PER_TURN = 4
MAX_VISION_TOTAL_BYTES = 10 * 1024 * 1024
# 发送给内网多模态模型时的单轮图片原始总字节预算（540 KB 原始 ≈ 720 KB Base64，
# 为正文与 JSON 预留 ~300 KB，确保整个 HTTP 请求体稳妥低于 Nginx 默认 1 MB 上限）
MAX_VISION_WIRE_RAW_BYTES = 540 * 1024

SENSITIVE_FILE_PATTERNS = (
    '.env', '.env.*', '*.pem', '*.key', '*.p12', '*.pfx', '*.jks', '*.keystore',
    'id_rsa', 'id_rsa.*', 'id_ed25519', 'id_ed25519.*',
    '*credentials*.json', 'ai_local*.json', 'secrets.json', 'secrets.yml', 'secrets.yaml',
)
_SENSITIVE_SAFE_TEMPLATES = frozenset({
    '.env.example', '.env.sample', '.env.template', '.env.dist',
})
_RAW_SOURCE_TOOLS = frozenset({'read_file', 'search_code', 'list_dir', 'find_files'})

IGNORED_DIR_NAMES = frozenset({
    '.git', '.svn', '.idea', '.gradle', 'target', 'build', 'out',
    'node_modules', '__pycache__', 'dist', '.pytest_cache', '.mypy_cache',
})


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def _new_id() -> str:
    return uuid.uuid4().hex


def _is_sensitive_credential_file(relative_path: str, resolved_path: str = '') -> bool:
    """判定文件是否属于真实凭据/密钥资产，防止模型直接读取或检索其明文内容。"""
    rel_norm = str(relative_path or '').replace('\\', '/').strip().lstrip('./')
    res_norm = str(resolved_path or '').replace('\\', '/').strip()
    base = os.path.basename(res_norm or rel_norm).lower()
    if not base:
        return False
    if base in _SENSITIVE_SAFE_TEMPLATES:
        return False
    for path_candidate in (rel_norm.lower(), res_norm.lower()):
        if not path_candidate:
            continue
        parts = [part for part in path_candidate.split('/') if part]
        for idx in range(len(parts) - 1):
            if parts[idx] == 'data' and parts[idx + 1] == 'ai_local':
                return True
    return any(fnmatch.fnmatch(base, pattern) for pattern in SENSITIVE_FILE_PATTERNS)


def _resolve_workspace_python(workspace_dir: str) -> str | None:
    """优先查找工作区虚拟环境 Python；非打包态回退 sys.executable；打包态查找 PATH。"""
    candidates = (
        os.path.join(workspace_dir, '.venv', 'Scripts', 'python.exe'),
        os.path.join(workspace_dir, 'venv', 'Scripts', 'python.exe'),
        os.path.join(workspace_dir, '.venv', 'bin', 'python'),
        os.path.join(workspace_dir, 'venv', 'bin', 'python'),
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    if not getattr(sys, 'frozen', False) and sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    return shutil.which('python') or shutil.which('python3')


def _run_cancelable_subprocess(
    cmd: list[str],
    *,
    cwd: str,
    timeout: float,
    cancel_cb=None,
) -> dict:
    """无交互、可取消的子进程执行封装（stdin=DEVNULL，取消或超时立即终止进程）。"""
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=creationflags,
        )
    except OSError as exc:
        return {'ok': False, 'error': str(exc), 'returncode': None, 'stdout': '', 'stderr': ''}

    deadline = time.monotonic() + max(0.1, float(timeout))

    def _terminate_proc() -> None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass

    while True:
        if cancel_cb and cancel_cb():
            _terminate_proc()
            return {
                'ok': False,
                'cancelled': True,
                'error': '任务已取消',
                'returncode': None,
                'stdout': '',
                'stderr': '',
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_proc()
            return {
                'ok': False,
                'timed_out': True,
                'error': f'命令超时（{int(timeout)}s）',
                'returncode': None,
                'stdout': '',
                'stderr': '',
            }
        try:
            stdout, stderr = proc.communicate(timeout=min(0.1, remaining))
            return {
                'ok': proc.returncode == 0,
                'returncode': proc.returncode,
                'stdout': stdout or '',
                'stderr': stderr or '',
            }
        except subprocess.TimeoutExpired:
            continue


def _canonical_workspace_key(workspace_dir: str) -> str:
    raw = str(workspace_dir or '').strip()
    if not raw:
        return ''
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(raw)))
    except OSError:
        return os.path.normcase(os.path.abspath(raw))


def _workspace_paths_overlap(key_a: str, key_b: str) -> bool:
    """Return True when two canonical workspace paths are equal or parent/child."""
    if not key_a or not key_b:
        return False
    if key_a == key_b:
        return True
    try:
        common = os.path.commonpath([key_a, key_b])
    except ValueError:
        return False
    return common == key_a or common == key_b


class WorkspaceExecutionGate:
    """Process-wide mutual-exclusion gate blocking same and parent/child workspaces."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holders: dict[str, str] = {}

    def try_acquire(self, workspace_dir: str, owner_id: str) -> bool:
        key = _canonical_workspace_key(workspace_dir)
        owner = str(owner_id or '').strip()
        if not key or not owner:
            return False
        with self._lock:
            for held_key, holder in self._holders.items():
                if holder != owner and _workspace_paths_overlap(held_key, key):
                    return False
            self._holders[key] = owner
            return True

    def release(self, workspace_dir: str, owner_id: str) -> bool:
        key = _canonical_workspace_key(workspace_dir)
        owner = str(owner_id or '').strip()
        if not key or not owner:
            return False
        with self._lock:
            if self._holders.get(key) == owner:
                self._holders.pop(key, None)
                return True
            return False

    def release_owner(self, owner_id: str) -> int:
        owner = str(owner_id or '').strip()
        if not owner:
            return 0
        removed = 0
        with self._lock:
            for key, holder in list(self._holders.items()):
                if holder == owner:
                    self._holders.pop(key, None)
                    removed += 1
        return removed

    def active_owner(self, workspace_dir: str) -> str | None:
        key = _canonical_workspace_key(workspace_dir)
        if not key:
            return None
        with self._lock:
            exact = self._holders.get(key)
            if exact is not None:
                return exact
            for held_key, holder in self._holders.items():
                if _workspace_paths_overlap(held_key, key):
                    return holder
            return None

    def is_locked(self, workspace_dir: str) -> bool:
        return self.active_owner(workspace_dir) is not None


GLOBAL_WORKSPACE_GATE = WorkspaceExecutionGate()


def _is_within_workspace(resolved: str, workspace_dir: str) -> bool:
    """realpath 后再比较，拦截 .. / 绝对路径 / junction 逃逸。"""
    try:
        real_path = os.path.normcase(os.path.realpath(resolved))
        real_root = os.path.normcase(os.path.realpath(workspace_dir))
        common = os.path.commonpath([real_path, real_root])
    except (OSError, ValueError):
        return False
    return common == real_root


def _normalize_workspace_relative_path(relative_path: str, workspace_dir: str, *, allow_root_slash: bool = False) -> str:
    """Normalize harmless model path prefixes (./, leading workspace folder name) without weakening containment."""
    raw = str(relative_path or '').strip()
    if not raw:
        return ''
    if allow_root_slash and raw in {'/', '\\', '.', './', '.\\'}:
        return '.'
    while raw.startswith('./') or raw.startswith('.\\'):
        raw = raw[2:]
    if not raw:
        return '.' if allow_root_slash else ''
    root_name = os.path.basename(os.path.normpath(workspace_dir or ''))
    if root_name:
        norm_raw = raw.replace('\\', '/')
        if norm_raw == root_name and allow_root_slash and not os.path.exists(os.path.join(workspace_dir, root_name)):
            return '.'
        prefix = root_name + '/'
        if norm_raw.startswith(prefix) and not os.path.exists(os.path.join(workspace_dir, root_name)):
            stripped = norm_raw[len(prefix):]
            if stripped:
                return stripped
    return raw


def validate_path(relative_path: str, workspace_dir: str) -> tuple[bool, str, str]:
    """校验相对路径不越界。返回 (ok, resolved_path, error_msg)。"""
    relative_path = _normalize_workspace_relative_path(relative_path, workspace_dir)
    if not relative_path:
        return False, '', '路径不能为空'

    import ntpath
    drive, _tail = ntpath.splitdrive(relative_path)
    if os.path.isabs(relative_path) or ntpath.isabs(relative_path) or drive:
        return False, '', '禁止绝对路径'

    try:
        resolved = os.path.realpath(os.path.join(workspace_dir, relative_path))
    except Exception as e:
        return False, '', f'路径解析失败: {e}'

    if not _is_within_workspace(resolved, workspace_dir):
        return False, '', '禁止越界访问'

    return True, resolved, ''


def space_or_root(relative: str, workspace_dir: str) -> str:
    """Resolve an SVN path inside the bound workspace, rejecting escapes."""
    rel = str(relative or '').strip()
    if not rel:
        return os.path.realpath(workspace_dir)
    ok, resolved, _ = validate_path(rel, workspace_dir)
    return resolved if ok else ''


def _newline_sequence(text: str) -> str:
    """Choose the dominant existing line ending, or platform default."""
    crlf = text.count('\r\n')
    lone_lf = text.count('\n') - crlf
    lone_cr = text.count('\r') - crlf
    counts = {'\r\n': crlf, '\n': lone_lf, '\r': lone_cr}
    best = max(counts.values(), default=0)
    if best <= 0:
        return os.linesep
    winners = {ending for ending, count in counts.items() if count == best}
    if len(winners) == 1:
        return next(iter(winners))
    for index, char in enumerate(text):
        ending = ('\r\n' if index + 1 < len(text) and text[index + 1] == '\n' else '\r') if char == '\r' else ('\n' if char == '\n' else '')
        if ending in winners:
            return ending
    return os.linesep


def _normalize_newlines(text: str) -> str:
    return str(text).replace('\r\n', '\n').replace('\r', '\n')


def _encode_text_for_format(text: str, encoding: str, newline: str) -> bytes:
    normalized = _normalize_newlines(text)
    formatted = normalized.replace('\n', newline)
    return formatted.encode(encoding, errors='strict')


def _file_fingerprint(path: str) -> tuple[bool, str]:
    """Capture presence and bytes for a confirm-time compare-before-write."""
    if not os.path.exists(path):
        return False, ''
    if not os.path.isfile(path):
        raise OSError('target is not a regular file')
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(128 * 1024), b''):
            digest.update(chunk)
    return True, digest.hexdigest()


def _create_exclusive_file(resolved: str, output: bytes, cancel_cb=None) -> None:
    """Atomically create a brand-new file using O_CREAT | O_EXCL (closes Windows TOCTOU)."""
    if cancel_cb and cancel_cb():
        raise InterruptedError('任务已取消')
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    fd = os.open(resolved, flags, 0o600)
    created = True
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(output)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        if created:
            try:
                os.unlink(resolved)
            except OSError:
                pass
        raise


def _publish_staged_file(staged, resolved, fingerprint, cancel_cb):
    if os.path.realpath(resolved) != resolved or _file_fingerprint(resolved) != fingerprint:
        raise FileExistsError("确认后文件已变化")
    if cancel_cb and cancel_cb():
        raise InterruptedError("任务已取消")
    if fingerprint[0]:
        os.replace(staged, resolved)
    elif os.name == 'nt':
        os.rename(staged, resolved)
    else:
        os.link(staged, resolved)


def _restore_quarantined_file_no_clobber(quarantine_path: str, target_path: str) -> bool:
    """Restore a quarantined file back to ``target_path`` without overwriting any new file."""
    if not os.path.exists(quarantine_path):
        return False
    try:
        if os.name == 'nt':
            # On Windows, os.rename raises FileExistsError if target_path already exists.
            os.rename(quarantine_path, target_path)
            return True
        # On POSIX, os.link raises FileExistsError if target_path already exists (never clobbers).
        os.link(quarantine_path, target_path)
        try:
            os.unlink(quarantine_path)
        except OSError:
            pass
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def _quarantine_and_delete_file(
    relative_path: str,
    resolved: str,
    expected_sha256: str,
    *,
    workspace_dir: str,
    cancel_cb=None,
    expected_stat=None,
    pre_rename_hook=None,
    pre_unlink_hook=None,
) -> dict:
    """R3/P0-3 quarantine-then-verify delete: isolate on same volume, re-verify hash & cancel, then unlink.

    Closes the classic TOCTOU delete window:
    - If an external editor replaced the target right before rename (or cancellation arrived),
      the quarantined newer file is restored non-destructively instead of being destroyed.
    - If an external editor created a new file at ``resolved`` right after rename and before
      final unlink, the new file at ``resolved`` is preserved and a conflict is reported.
    """
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未删除文件'}
    ok, re_resolved, err = validate_path(relative_path, workspace_dir)
    if not ok or os.path.normcase(re_resolved) != os.path.normcase(resolved):
        return {'ok': False, 'file_changed': True, 'error': err or '备份后目标路径已变化，拒绝删除'}
    if not os.path.exists(resolved):
        return {'ok': False, 'file_changed': True, 'error': '目标文件在提交前已被移除'}
    try:
        st_now = os.lstat(resolved)
        if expected_stat is not None:
            if (
                st_now.st_ino != expected_stat.st_ino
                or st_now.st_size != expected_stat.st_size
                or st_now.st_mtime_ns != expected_stat.st_mtime_ns
            ):
                return {'ok': False, 'file_changed': True, 'error': '备份后文件已变化，已保留当前文件并拒绝删除'}
        cur_exists, cur_sha = _file_fingerprint(resolved)
    except OSError:
        return {'ok': False, 'file_changed': True, 'error': '提交前无法校验目标文件状态，拒绝删除'}
    if not cur_exists or cur_sha != expected_sha256:
        return {'ok': False, 'file_changed': True, 'error': '备份后文件已变化，已保留当前文件并拒绝删除'}
    if cancel_cb and cancel_cb():
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未删除文件'}

    parent = os.path.dirname(resolved)
    if not _is_within_workspace(parent, workspace_dir):
        return {'ok': False, 'error': '目标目录不在当前工作区'}

    if callable(pre_rename_hook):
        pre_rename_hook()

    quarantine_path = os.path.join(parent, f'.pengtools-del-{uuid.uuid4().hex[:12]}.tmp')
    try:
        os.rename(resolved, quarantine_path)
    except FileNotFoundError:
        return {'ok': False, 'file_changed': True, 'error': '目标文件在提交前已被移除'}
    except OSError as exc:
        return {'ok': False, 'error': f'删除隔离失败: {type(exc).__name__}'}

    # Post-quarantine verification: hash isolated file & check cancellation before final unlink
    try:
        q_exists, q_sha = _file_fingerprint(quarantine_path)
    except OSError:
        _restore_quarantined_file_no_clobber(quarantine_path, resolved)
        return {'ok': False, 'file_changed': True, 'error': '隔离后校验失败，已尽量恢复原文件'}

    cancelled_now = bool(cancel_cb and cancel_cb())
    if cancelled_now or (not q_exists) or q_sha != expected_sha256:
        restored = _restore_quarantined_file_no_clobber(quarantine_path, resolved)
        if not restored and os.path.exists(quarantine_path):
            # Target slot was already recreated by another writer; preserve quarantined newer copy safely
            fallback_keep = os.path.join(parent, f'{os.path.basename(resolved)}.preserved-{uuid.uuid4().hex[:8]}')
            try:
                os.rename(quarantine_path, fallback_keep)
            except OSError:
                pass
        if cancelled_now:
            return {'ok': False, 'cancelled': True, 'error': '任务已取消，已保留原文件'}
        return {'ok': False, 'file_changed': True, 'error': '提交窗口内文件发生变化，已还原最新文件并拒绝删除'}

    if callable(pre_unlink_hook):
        pre_unlink_hook()

    # If another writer recreated target at `resolved` while we verified `quarantine_path`, preserve it!
    if os.path.exists(resolved):
        try:
            os.unlink(quarantine_path)
        except OSError:
            pass
        return {'ok': False, 'file_changed': True, 'error': '提交窗口内目标路径出现新文件，已保留新文件并报告冲突'}

    try:
        os.unlink(quarantine_path)
    except OSError as exc:
        _restore_quarantined_file_no_clobber(quarantine_path, resolved)
        return {'ok': False, 'error': f'删除失败: {type(exc).__name__}'}
    return {'ok': True}


def _quarantine_swap_restore_file(
    resolved: str,
    orig_bytes: bytes,
    expected_current_sha256: str,
    *,
    workspace_dir: str,
    pre_quarantine_hook=None,
    pre_publish_hook=None,
) -> dict:
    """Lossless two-phase quarantine-swap rollback for an existing modified file (P0-3).

    Eliminates destructive ``os.replace`` clobbering of concurrent external writes:
    1. Stage ``orig_bytes`` into ``staged`` (fsynced).
    2. Pre-check writability and fingerprint == ``expected_current_sha256``.
    3. Atomically quarantine live ``resolved`` -> ``displaced`` via ``os.rename`` (non-destructive).
    4. Hash ``displaced``. If ``displaced`` != ``expected_current_sha256``, restore the user's
       newer version non-destructively back to ``resolved`` and report conflict.
    5. Publish ``staged`` into vacated ``resolved`` via non-clobbering exclusive rename/link
       (fails if a concurrent writer created a new file at ``resolved``).
    6. Unlink verified Agent-version ``displaced`` only after publish succeeds.
    """
    parent = os.path.dirname(resolved)
    if not _is_within_workspace(parent, workspace_dir):
        return {'ok': False, 'error': '目标目录越界'}
    if not os.path.exists(resolved):
        return {'ok': False, 'file_changed': True, 'error': '恢复前目标文件已不存在，已跳过'}
    if not os.access(resolved, os.W_OK):
        return {'ok': False, 'error': 'PermissionError'}

    cur_exists, cur_sha = _file_fingerprint(resolved)
    if not cur_exists or cur_sha != expected_current_sha256:
        return {'ok': False, 'file_changed': True, 'error': '恢复前检测到目标文件发生变化，已保留当前文件'}

    staged = None
    displaced = os.path.join(parent, f'.pengtools-rb-old-{uuid.uuid4().hex[:12]}.tmp')
    displaced_active = False
    try:
        fd, staged = tempfile.mkstemp(prefix='.pengtools-rb-', suffix='.tmp', dir=parent)
        with os.fdopen(fd, 'wb') as out:
            out.write(orig_bytes)
            out.flush()
            os.fsync(out.fileno())
        try:
            shutil.copymode(resolved, staged)
        except OSError:
            pass

        if callable(pre_quarantine_hook):
            pre_quarantine_hook()

        # Phase 1: Non-destructive quarantine of live target file
        try:
            os.rename(resolved, displaced)
            displaced_active = True
        except FileNotFoundError:
            return {'ok': False, 'file_changed': True, 'error': '恢复前目标文件已被移除'}
        except OSError as exc:
            return {'ok': False, 'error': type(exc).__name__}

        # Phase 2: Verify the displaced file really was the Agent-written version
        try:
            disp_exists, disp_sha = _file_fingerprint(displaced)
        except OSError:
            if _restore_quarantined_file_no_clobber(displaced, resolved):
                displaced_active = False
            return {'ok': False, 'file_changed': True, 'error': '隔离后校验失败，已还原当前文件'}

        if (not disp_exists) or disp_sha != expected_current_sha256:
            restored_user = _restore_quarantined_file_no_clobber(displaced, resolved)
            if restored_user:
                displaced_active = False
            elif os.path.exists(displaced):
                fallback_keep = os.path.join(parent, f'{os.path.basename(resolved)}.preserved-{uuid.uuid4().hex[:8]}')
                try:
                    os.rename(displaced, fallback_keep)
                    displaced_active = False
                except OSError:
                    pass
            return {
                'ok': False,
                'file_changed': True,
                'error': '替换窗口内检测到并发写入，已完整保留用户最新版本并报告冲突',
                'current_sha256': disp_sha if disp_exists else None,
            }

        if callable(pre_publish_hook):
            pre_publish_hook()

        # Phase 3: Non-clobbering exclusive publish into vacated path
        published = _restore_quarantined_file_no_clobber(staged, resolved)
        if not published:
            if os.path.exists(resolved):
                # Concurrent writer created a brand-new file at `resolved` between Phase 1 and Phase 3.
                # Preserve the user's new file untouched and discard verified old Agent copy.
                try:
                    os.unlink(displaced)
                    displaced_active = False
                except OSError:
                    pass
                return {
                    'ok': False,
                    'file_changed': True,
                    'error': '发布窗口内目标路径出现新文件，已保留新文件并报告冲突',
                }
            # Transient OSError while target slot is still vacant: restore `displaced` so target never vanishes.
            if _restore_quarantined_file_no_clobber(displaced, resolved):
                displaced_active = False
            return {'ok': False, 'error': '发布恢复文件失败，已还原原状'}
        staged = None

        # Phase 4: Remove verified old Agent copy
        try:
            os.unlink(displaced)
            displaced_active = False
        except OSError:
            pass
        return {'ok': True}
    except OSError as exc:
        if displaced_active and not os.path.exists(resolved):
            if _restore_quarantined_file_no_clobber(displaced, resolved):
                displaced_active = False
        return {'ok': False, 'error': type(exc).__name__}
    finally:
        if staged is not None and os.path.exists(staged):
            try:
                os.unlink(staged)
            except OSError:
                pass


def _commit_file_bytes(
    resolved: str,
    output: bytes,
    fingerprint: tuple[bool, str],
    cancel_cb=None,
    *,
    workspace_dir: str,
    pre_commit_hook=None,
) -> dict:
    """Stage a complete file beside the target and publish it atomically."""
    if len(output) > MAX_FILE_SIZE:
        return {'ok': False, 'error': f'写入后文件超过 {MAX_FILE_SIZE // 1024}KB 限制'}
    if callable(pre_commit_hook):
        pre_commit_hook()
    staged = None
    try:
        if fingerprint[0] and os.path.exists(resolved) and not os.access(resolved, os.W_OK):
            return {'ok': False, 'error': '目标文件不可写'}
        parent = os.path.dirname(resolved)
        if not os.path.isdir(workspace_dir) or not _is_within_workspace(parent, workspace_dir):
            return {'ok': False, 'error': '目标目录不在当前工作区'}
        if cancel_cb and cancel_cb():
            raise InterruptedError
        if not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.realpath(parent) != parent or not _is_within_workspace(parent, workspace_dir):
            return {'ok': False, 'error': '确认后目标目录已变化，拒绝写入'}

        if not fingerprint[0]:
            if os.path.realpath(resolved) != resolved:
                raise FileExistsError('确认后文件已变化')
            _create_exclusive_file(resolved, output, cancel_cb=cancel_cb)
        else:
            descriptor, staged = tempfile.mkstemp(prefix='.pengtools-write-', suffix='.tmp', dir=parent)
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(output)
                stream.flush()
                os.fsync(stream.fileno())
            if os.path.exists(resolved):
                shutil.copymode(resolved, staged)
            _publish_staged_file(staged, resolved, fingerprint, cancel_cb)
    except InterruptedError:
        return {'ok': False, 'cancelled': True, 'error': '任务已取消，未提交文件变更'}
    except FileExistsError:
        return {'ok': False, 'error': '确认后文件已变化，请重新预览', 'file_changed': True}
    except OSError as exc:
        return {'ok': False, 'error': f'写入失败: {type(exc).__name__}'}
    finally:
        if staged is not None:
            try:
                os.unlink(staged)
            except OSError:
                pass
    return {'ok': True}
