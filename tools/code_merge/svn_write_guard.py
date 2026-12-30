# -*- coding: utf-8 -*-
"""AI 代码合并受限写入通道与工作副本独占任务锁（Stage 3A：仅限非递归精准回滚与进程锁）。

硬安全约束：
- Stage 3A 仅开放单路径非递归 `svn revert --depth empty <target@>`，严禁 `merge`、`commit`、`resolve` 或递归 `revert -R`；
- 所有路径统一经 `resolve_safe_wc_path` 核验 `os.path.realpath`、禁止 `..`/符号链接/NTFS 目录联接逃逸，并按 SVN peg-rev 规则转义 `@`；
- 同一目标工作副本同时仅允许一个任务持锁，锁文件存放在工作副本外部（`CODE_MERGE_TASKS_DIR/locks/`）；
- 进程存活检查严格区分 `alive` / `exited` / `unknown` 三态（查询失败或权限不足 fail-closed 视为 `unknown` 禁止抢锁）；
- 锁记录同时追踪宿主 PID 与在途子 SVN 进程 PID，并采用串行原子 `.reclaim` 互斥与 `lock_nonce` 核验回收死锁，杜绝并发删锁。
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from config import CODE_MERGE_TASKS_DIR
from tools.code_merge.models import SvnCommandResult
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    canonical_svn_url,
    decode_diagnostic_bytes,
    format_peg_target,
    get_single_path_status_entry,
    redact_sensitive_text,
    svn_binary,
)

# Stage 3A 允许通过受限写入通道执行的唯一 SVN 写子命令（保持只读/回滚边界不变）
ALLOWED_STAGE3A_WRITE_SUBCOMMANDS = frozenset({'revert'})
# Stage 3B 受控写入白名单（严禁 commit / update / switch / delete / add / propset 等）
ALLOWED_STAGE3B_WRITE_SUBCOMMANDS = frozenset({'revert', 'merge', 'resolve'})
_FORBIDDEN_WRITE_SUBCOMMANDS = frozenset({
    'commit', 'ci', 'update', 'up', 'switch', 'sw', 'delete', 'del', 'rm',
    'add', 'propset', 'ps', 'propdel', 'pd', 'propedit', 'pe', 'mkdir',
    'copy', 'cp', 'move', 'mv', 'import', 'lock', 'unlock', 'changelist',
})
_FORBIDDEN_MERGE_FLAGS = frozenset({
    '-R', '--recursive', '--force', '--ignore-ancestry', '--record-only', '--dry-run', '--reintegrate',
})
_FORBIDDEN_RECURSIVE_FLAGS = frozenset({'-R', '--recursive'})
_CONFLICT_MARKER_LINE_RE = re.compile(
    rb'^(?:<{7}(?:[ \t][^\r\n]*)?|>{7}(?:[ \t][^\r\n]*)?|={7}|\|{7}(?:[ \t][^\r\n]*)?)\r?$'
)


class WorkingCopyLockError(RuntimeError):
    """目标工作副本任务锁冲突、进程状态未知或无法持久化锁文件。"""

    def __init__(self, code: str, message: str, *, lock_info: 'TaskLockInfo | None' = None):
        super().__init__(message)
        self.code = code
        self.lock_info = lock_info


@dataclass(frozen=True)
class TaskLockInfo:
    """工作副本外部独占锁记录（含锁实例唯一 nonce 与在途子 SVN 进程信息）。"""

    task_id: str
    wc_path: str
    pid: int
    process_create_time: int
    hostname: str
    acquired_at: str
    active_operation: str = 'idle'
    active_batch_id: str = ''
    lock_nonce: str = ''
    child_pid: int = 0
    child_process_create_time: int = 0
    child_state: str = 'none'  # 'none' | 'launching' | 'running' | 'unconfirmed_exit'
    child_command_summary: str = ''
    retained_for_child_exit: bool = False
    lock_file: str = ''

    def to_dict(self) -> dict:
        return {
            'task_id': self.task_id,
            'wc_path': self.wc_path,
            'pid': int(self.pid),
            'process_create_time': int(self.process_create_time),
            'hostname': self.hostname,
            'acquired_at': self.acquired_at,
            'active_operation': self.active_operation,
            'active_batch_id': self.active_batch_id,
            'lock_nonce': self.lock_nonce,
            'child_pid': int(self.child_pid),
            'child_process_create_time': int(self.child_process_create_time),
            'child_state': self.child_state,
            'child_command_summary': self.child_command_summary,
            'retained_for_child_exit': bool(self.retained_for_child_exit),
        }

    @classmethod
    def from_dict(cls, data: dict, *, lock_file: str = '') -> 'TaskLockInfo':
        raw_cstate = str(data.get('child_state') or 'none').strip().lower()
        if raw_cstate not in ('none', 'launching', 'running', 'unconfirmed_exit'):
            raw_cstate = 'unconfirmed_exit'
        return cls(
            task_id=str(data.get('task_id') or '').strip(),
            wc_path=str(data.get('wc_path') or '').strip(),
            pid=int(data.get('pid') or 0),
            process_create_time=int(data.get('process_create_time') or 0),
            hostname=str(data.get('hostname') or '').strip(),
            acquired_at=str(data.get('acquired_at') or '').strip(),
            active_operation=str(data.get('active_operation') or 'idle').strip(),
            active_batch_id=str(data.get('active_batch_id') or '').strip(),
            lock_nonce=str(data.get('lock_nonce') or '').strip(),
            child_pid=int(data.get('child_pid') or 0),
            child_process_create_time=int(data.get('child_process_create_time') or 0),
            child_state=raw_cstate,
            child_command_summary=str(data.get('child_command_summary') or '').strip(),
            retained_for_child_exit=bool(data.get('retained_for_child_exit', False)),
            lock_file=lock_file,
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def normalize_wc_key(wc_path: str) -> str:
    """规范化工作副本真实路径（解析符号链接与目录联接），用于跨任务定位同一目录的锁与日志。"""
    raw = str(wc_path or '').strip()
    if not raw:
        return ''
    return os.path.normcase(os.path.realpath(os.path.abspath(raw)))


def lock_file_path_for_wc(wc_path: str, *, tasks_dir: str | None = None) -> str:
    base_dir = os.path.abspath(tasks_dir or CODE_MERGE_TASKS_DIR)
    locks_dir = os.path.join(base_dir, 'locks')
    key_hash = hashlib.sha256(normalize_wc_key(wc_path).encode('utf-8')).hexdigest()[:24]
    return os.path.join(locks_dir, f'wc-{key_hash}.lock.json')


def _is_link_or_junction(path: str) -> bool:
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, 'isjunction', None)
    if callable(isjunction):
        try:
            if isjunction(path):
                return True
        except OSError:
            return True
    return False


def resolve_safe_wc_path(wc_root: str, rel_path: str) -> tuple[str, str]:
    """统一校验工作副本子路径安全性（拒绝 `..`、绝对路径、符号链接、NTFS 目录联接及目录逃逸）。

    返回 `(norm_rel_path, target_abs_path)`；任何越界或链接逃逸立即抛出 `CodeMergeSvnError`。
    """
    raw_root = str(wc_root or '').strip()
    if not raw_root:
        raise CodeMergeSvnError('目标工作副本路径不能为空。')
    abs_root = os.path.abspath(raw_root)
    if not os.path.isdir(abs_root):
        raise CodeMergeSvnError(f'目标工作副本目录不存在：{wc_root}')
    real_root = os.path.realpath(abs_root)

    raw_rel = str(rel_path or '')
    if '\x00' in raw_rel:
        raise CodeMergeSvnError('路径包含非法空字节，已拒绝操作。')
    norm_raw = raw_rel.replace('\\', '/').strip()
    if norm_raw in ('', '.'):
        return '', abs_root
    if os.path.isabs(raw_rel) or norm_raw.startswith('/') or (len(norm_raw) >= 2 and norm_raw[1] == ':'):
        raise CodeMergeSvnError(f'禁止传入绝对路径作为工作副本子路径：{rel_path}')

    segments = [seg for seg in norm_raw.split('/') if seg not in ('', '.')]
    if any(seg == '..' for seg in segments):
        raise CodeMergeSvnError(f'非法路径（禁止包含 .. 越界段）：{rel_path}')
    if not segments:
        return '', abs_root

    # 逐段检查每一层目录与叶子节点，拒绝任何符号链接或 NTFS 目录联接（防联接指向工作副本外）
    cur = abs_root
    for seg in segments:
        cur = os.path.join(cur, seg)
        if os.path.lexists(cur) and _is_link_or_junction(cur):
            raise CodeMergeSvnError(f'路径经过符号链接或目录联接（禁止穿透工作副本边界）：{"/".join(segments)}')

    target_abs = os.path.abspath(cur)
    real_target = os.path.realpath(target_abs)
    try:
        common = os.path.commonpath([os.path.normcase(real_root), os.path.normcase(real_target)])
    except ValueError as exc:
        raise CodeMergeSvnError(f'目标路径不在目标工作副本内：{rel_path}') from exc
    if common != os.path.normcase(real_root):
        raise CodeMergeSvnError(f'目标真实路径越出工作副本边界：{rel_path}')
    return '/'.join(segments), target_abs


def _query_process_state_raw(pid: int) -> tuple[str, int, str]:
    """底层三态进程核查：返回 `(state, create_time, detail)`，其中 `state` ∈ `{'alive', 'exited', 'unknown'}`。"""
    pid_int = int(pid or 0)
    if pid_int <= 0:
        return 'exited', 0, '无有效进程号'
    if os.name == 'nt':
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_INVALID_PARAMETER = 87

        class _FILETIME(ctypes.Structure):
            _fields_ = [('dwLowDateTime', ctypes.c_uint32), ('dwHighDateTime', ctypes.c_uint32)]

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        ctypes.set_last_error(0)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            err_code = ctypes.get_last_error()
            if err_code == ERROR_INVALID_PARAMETER:
                return 'exited', 0, f'进程 PID={pid_int} 已退出'
            return 'unknown', 0, f'无法查询进程 PID={pid_int} 状态（Win32 错误码 {err_code}），按安全原则视为状态未知'
        try:
            exit_code = ctypes.c_uint32(0)
            ctypes.set_last_error(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                err_code = ctypes.get_last_error()
                return 'unknown', 0, f'读取进程 PID={pid_int} 退出码失败（错误码 {err_code}）'
            if exit_code.value != STILL_ACTIVE:
                return 'exited', 0, f'进程 PID={pid_int} 已退出（exit_code={exit_code.value}）'
            c_time = _FILETIME()
            e_time = _FILETIME()
            k_time = _FILETIME()
            u_time = _FILETIME()
            ctypes.set_last_error(0)
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(c_time),
                ctypes.byref(e_time),
                ctypes.byref(k_time),
                ctypes.byref(u_time),
            ):
                err_code = ctypes.get_last_error()
                return 'unknown', 0, f'读取进程 PID={pid_int} 创建时间失败（错误码 {err_code}）'
            ct = (int(c_time.dwHighDateTime) << 32) | int(c_time.dwLowDateTime)
            return 'alive', ct, f'进程 PID={pid_int} 仍在运行'
        finally:
            kernel32.CloseHandle(handle)

    # 非 Windows 兜底
    try:
        os.kill(pid_int, 0)
        return 'alive', 1, f'进程 PID={pid_int} 仍在运行'
    except ProcessLookupError:
        return 'exited', 0, f'进程 PID={pid_int} 已退出'
    except PermissionError:
        return 'unknown', 0, f'无权查询进程 PID={pid_int} 状态（EPERM），按安全原则视为状态未知'
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return 'exited', 0, f'进程 PID={pid_int} 已退出'
        return 'unknown', 0, f'查询进程 PID={pid_int} 失败：{exc}'


def get_process_create_time(pid: int) -> int:
    """读取指定进程创建时间（Windows FILETIME 64 位整数；进程不可访问或已退出返回 0）。"""
    state, ct, _ = _query_process_state_raw(pid)
    return ct if state == 'alive' else 0


def inspect_process_liveness(
    pid: int,
    expected_create_time: int = 0,
    *,
    expected_hostname: str = '',
) -> tuple[str, str]:
    """严格三态核查单个进程存活状态：返回 `('alive' | 'exited' | 'unknown', reason)`。"""
    pid_int = int(pid or 0)
    if pid_int <= 0:
        return 'exited', '无有效进程号'
    cur_host = socket.gethostname()
    if expected_hostname and expected_hostname.casefold() != cur_host.casefold():
        return 'unknown', f'锁由其他主机 `{expected_hostname}` 持有，当前主机 `{cur_host}` 无法确认原操作已结束'

    state, live_ct, detail = _query_process_state_raw(pid_int)
    if state == 'exited':
        return 'exited', detail
    if state == 'unknown':
        return 'unknown', detail
    if expected_create_time > 0 and live_ct > 0 and live_ct != expected_create_time:
        return 'exited', f'原进程 PID={pid_int} 已退出（系统 PID 已复用，创建时间不匹配）'
    return 'alive', detail


def inspect_lock_owner_state(
    lock_info: TaskLockInfo,
    *,
    process_state_checker=None,
) -> tuple[str, str]:
    """同时核查锁记录的宿主进程与在途子 SVN 进程状态：任一为 `alive`、`launching` 或 `unknown` 均阻断并发操作。"""
    checker = process_state_checker or inspect_process_liveness

    def _normalize_res(raw) -> tuple[str, str]:
        # 兼容返回 `(bool, str)` 的旧式测试桩与返回 `('alive'|'exited'|'unknown', str)` 的三态检查器
        st, msg = raw
        if isinstance(st, bool):
            return ('alive' if st else 'exited'), str(msg)
        st_s = str(st).strip().lower()
        if st_s not in ('alive', 'exited', 'unknown'):
            return 'unknown', str(msg)
        return st_s, str(msg)

    # P1-04：启动子进程前已持久化 `launching`，若宿主在登记子 PID 前崩溃，无法排除子 SVN 仍在运行 -> fail-closed!
    if lock_info.child_state == 'launching' and lock_info.child_pid <= 0:
        return (
            'unknown',
            f'任务锁记录 SVN 子进程正处于启动中（尚未登记 PID，命令：{lock_info.child_command_summary or "revert"}），'
            '无法确认子进程是否已退出，按安全原则禁止自动回收锁',
        )

    # P1-04：因前一次超时/清理失败而保留的保护锁，严格按遗留子进程是否确认退出决定是否放行恢复
    if lock_info.retained_for_child_exit:
        if lock_info.child_pid <= 0:
            return (
                'unknown',
                '保护锁因前一次 SVN 子进程退出状态未确认而保留，且缺少有效子进程 PID，禁止自动回收锁',
            )
        c_state, c_msg = _normalize_res(checker(
            lock_info.child_pid,
            lock_info.child_process_create_time,
            expected_hostname=lock_info.hostname,
        ))
        if c_state == 'alive':
            return 'alive', f'前一次异常/超时的 SVN 子进程仍在运行（{c_msg}），保护锁持续保留并禁止并发操作'
        if c_state == 'unknown':
            return 'unknown', f'无法确认前一次遗留 SVN 子进程状态（{c_msg}），保护锁持续保留并禁止并发操作'
        return 'exited', f'前一次遗留 SVN 子进程已确认退出（{c_msg}），可安全回收保护锁并恢复核查'

    host_state, host_msg = _normalize_res(checker(
        lock_info.pid,
        lock_info.process_create_time,
        expected_hostname=lock_info.hostname,
    ))
    if host_state == 'alive':
        return 'alive', f'宿主进程仍在运行（{host_msg}）'

    child_state = 'exited'
    child_msg = ''
    if lock_info.child_pid > 0:
        child_state, child_msg = _normalize_res(checker(
            lock_info.child_pid,
            lock_info.child_process_create_time,
            expected_hostname=lock_info.hostname,
        ))
        if child_state == 'alive':
            return 'alive', f'原 SVN 子进程仍在运行（{child_msg}），即使宿主已退出仍禁止并发操作'
    elif lock_info.child_state == 'unconfirmed_exit':
        return 'unknown', '原 SVN 子进程退出状态未确认且缺少有效 PID，禁止自动回收锁'

    if host_state == 'unknown':
        return 'unknown', f'宿主进程状态无法确认（{host_msg}）'
    if child_state == 'unknown':
        return 'unknown', f'原 SVN 子进程状态无法确认（{child_msg}）'
    return 'exited', host_msg


def is_lock_process_alive(
    pid: int,
    expected_create_time: int = 0,
    *,
    expected_hostname: str = '',
) -> tuple[bool, str]:
    """兼容接口：返回 `(is_alive_or_unknown, reason)`；fail-closed 时 `unknown` 也返回 True。"""
    state, reason = inspect_process_liveness(
        pid,
        expected_create_time,
        expected_hostname=expected_hostname,
    )
    return (state != 'exited'), reason


def read_wc_lock(wc_path: str, *, tasks_dir: str | None = None) -> tuple[TaskLockInfo | None, str]:
    """只读检查目标工作副本锁文件。返回 `(lock_info, corrupt_error)`。"""
    lpath = lock_file_path_for_wc(wc_path, tasks_dir=tasks_dir)
    if not os.path.exists(lpath):
        return None, ''
    try:
        with open(lpath, 'r', encoding='utf-8') as stream:
            raw = json.load(stream)
        if not isinstance(raw, dict):
            return None, f'任务锁文件格式损坏（非 JSON 对象）：{lpath}'
        return TaskLockInfo.from_dict(raw, lock_file=lpath), ''
    except (OSError, ValueError, TypeError) as exc:
        return None, f'无法读取任务锁文件：{redact_sensitive_text(str(exc))}'


def _write_lock_atomic_replace(lock_path: str, info: TaskLockInfo) -> None:
    directory = os.path.dirname(os.path.abspath(lock_path)) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix='.wc-lock-', suffix='.tmp', dir=directory, text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(info.to_dict(), stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, lock_path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


class WorkingCopyTaskLock:
    """目标工作副本独占锁（外部存储、三态进程校验、子 SVN PID 追踪与无竞态串行回收）。"""

    def __init__(
        self,
        wc_path: str,
        *,
        task_id: str,
        active_operation: str = 'idle',
        active_batch_id: str = '',
        tasks_dir: str | None = None,
        process_liveness_checker=None,
    ):
        self.wc_path = os.path.realpath(os.path.abspath(str(wc_path or '').strip()))
        self.task_id = str(task_id or '').strip()
        self.active_operation = str(active_operation or 'idle').strip()
        self.active_batch_id = str(active_batch_id or '').strip()
        self.tasks_dir = tasks_dir
        self._liveness_checker = process_liveness_checker
        self.lock_path = lock_file_path_for_wc(self.wc_path, tasks_dir=tasks_dir)
        self._reclaim_mutex_path = f'{self.lock_path}.reclaim'
        self.info: TaskLockInfo | None = None
        self._acquired = False
        self._retain_lock_on_release = False

    def _create_lock_exclusive(self) -> TaskLockInfo:
        cur_pid = os.getpid()
        info = TaskLockInfo(
            task_id=self.task_id,
            wc_path=self.wc_path,
            pid=cur_pid,
            process_create_time=get_process_create_time(cur_pid),
            hostname=socket.gethostname(),
            acquired_at=_utc_now_iso(),
            active_operation=self.active_operation,
            active_batch_id=self.active_batch_id,
            lock_nonce=uuid.uuid4().hex,
            lock_file=self.lock_path,
        )
        payload = json.dumps(info.to_dict(), ensure_ascii=False, indent=2).encode('utf-8')
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            other, _ = read_wc_lock(self.wc_path, tasks_dir=self.tasks_dir)
            raise WorkingCopyLockError(
                'LOCK_CONCURRENT_ACQUIRE',
                '目标工作副本同时被另一任务锁定，已中止当前操作。',
                lock_info=other,
            ) from exc
        except OSError as exc:
            raise WorkingCopyLockError('LOCK_WRITE_FAILED', f'无法创建工作副本任务锁：{exc}') from exc

        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception as exc:
            try:
                os.unlink(self.lock_path)
            except OSError:
                pass
            raise WorkingCopyLockError('LOCK_WRITE_FAILED', f'写入工作副本任务锁失败：{exc}') from exc

        self.info = info
        self._acquired = True
        return info

    def acquire(self, *, allow_reclaim_stale: bool = False) -> TaskLockInfo:
        """获取独占锁。

        - 优先尝试原子 `O_CREAT | O_EXCL` 直接建锁；
        - 若锁已存在，核查原宿主与子 SVN 进程三态：
          - `alive` -> 抛出 `LOCK_HELD_BY_LIVE_PROCESS`；
          - `unknown` -> 抛出 `LOCK_OWNER_STATE_UNKNOWN`（绝不误当已退出！）；
          - `exited` -> 仅在 `allow_reclaim_stale=True` 时，通过独占 `.reclaim` 互斥锁核对 `lock_nonce` 后串行回收并原子建新锁，
            确保两个恢复者并发回收时最多仅一个成功、绝不误删对方刚建好的锁。
        """
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        try:
            return self._create_lock_exclusive()
        except WorkingCopyLockError as first_exc:
            if first_exc.code != 'LOCK_CONCURRENT_ACQUIRE':
                raise

        existing, corrupt_err = read_wc_lock(self.wc_path, tasks_dir=self.tasks_dir)
        if corrupt_err:
            raise WorkingCopyLockError('LOCK_CORRUPTED', f'目标工作副本任务锁损坏，禁止并发操作：{corrupt_err}')
        if existing is None:
            return self._create_lock_exclusive()

        owner_state, reason = inspect_lock_owner_state(existing, process_state_checker=self._liveness_checker)
        if owner_state == 'alive':
            raise WorkingCopyLockError(
                'LOCK_HELD_BY_LIVE_PROCESS',
                f'目标工作副本已有运行中的合并/回滚任务（task={existing.task_id}，{reason}），禁止并行继续或还原。',
                lock_info=existing,
            )
        if owner_state == 'unknown':
            raise WorkingCopyLockError(
                'LOCK_OWNER_STATE_UNKNOWN',
                f'无法确认原任务锁持有者状态（task={existing.task_id}，{reason}），已按安全原则保留锁并禁止并发写入。',
                lock_info=existing,
            )
        if not allow_reclaim_stale:
            raise WorkingCopyLockError(
                'STALE_CRASH_LOCK_EXISTS',
                f'目标工作副本存在未清理的异常中断任务锁（task={existing.task_id}，{reason}），请先执行恢复核查。',
                lock_info=existing,
            )

        # 串行原子回收互斥锁，防止两个恢复者同时删掉对方新建的锁
        try:
            rfd = os.open(self._reclaim_mutex_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(rfd)
        except FileExistsError as exc:
            raise WorkingCopyLockError(
                'LOCK_RECLAIM_CONCURRENT',
                '另一恢复操作正在回收残留任务锁，已中止当前并发尝试。',
                lock_info=existing,
            ) from exc
        except OSError as exc:
            raise WorkingCopyLockError('LOCK_RECLAIM_FAILED', f'无法创建锁回收互斥文件：{exc}') from exc

        try:
            rechecked, re_err = read_wc_lock(self.wc_path, tasks_dir=self.tasks_dir)
            if re_err:
                raise WorkingCopyLockError('LOCK_CORRUPTED', f'锁回收复核失败：{re_err}')
            if rechecked is not None:
                if existing.lock_nonce and rechecked.lock_nonce != existing.lock_nonce:
                    raise WorkingCopyLockError(
                        'LOCK_CONCURRENT_ACQUIRE',
                        '残留任务锁已被另一并发恢复者接管，已中止当前操作。',
                        lock_info=rechecked,
                    )
                re_state, re_reason = inspect_lock_owner_state(rechecked, process_state_checker=self._liveness_checker)
                if re_state != 'exited':
                    raise WorkingCopyLockError(
                        'LOCK_HELD_BY_LIVE_PROCESS' if re_state == 'alive' else 'LOCK_OWNER_STATE_UNKNOWN',
                        f'锁回收复核期间原持有者状态为 {re_state}（{re_reason}），已中止回收。',
                        lock_info=rechecked,
                    )
                try:
                    os.unlink(self.lock_path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise WorkingCopyLockError('LOCK_RECLAIM_FAILED', f'无法清理已退出的残留任务锁：{exc}') from exc
            return self._create_lock_exclusive()
        finally:
            try:
                os.unlink(self._reclaim_mutex_path)
            except OSError:
                pass

    def mark_child_launching(self, command_summary: str = 'svn revert') -> None:
        """P1-04：启动 SVN 子进程之前先持久化 `launching` 状态，防止宿主在启动与登记 PID 间退出导致误判无子进程。"""
        if not self._acquired or self.info is None:
            return
        updated = replace(
            self.info,
            child_pid=0,
            child_process_create_time=0,
            child_state='launching',
            child_command_summary=redact_sensitive_text(str(command_summary or 'svn revert'))[:120],
            retained_for_child_exit=False,
        )
        _write_lock_atomic_replace(self.lock_path, updated)
        self.info = updated

    def register_child_process(self, child_pid: int) -> None:
        """将当前在途 SVN 子进程 PID 与创建时间同步持久化到锁文件（用于宿主意外退出时追踪子进程）。"""
        if not self._acquired or self.info is None:
            return
        cpid = int(child_pid or 0)
        cct = get_process_create_time(cpid) if cpid > 0 else 0
        updated = replace(
            self.info,
            child_pid=cpid,
            child_process_create_time=cct,
            child_state='running' if cpid > 0 else 'launching',
            retained_for_child_exit=False,
        )
        _write_lock_atomic_replace(self.lock_path, updated)
        self.info = updated

    def mark_child_unconfirmed_exit(self, child_pid: int = 0) -> None:
        """P1-04 / P1-B：子进程终止失败或再次等待仍未退出时，标记 `unconfirmed_exit` 但保持 `retained_for_child_exit=False`
        （宿主仍在执行失败落账与最终状态保存，绝不允许在宿主调用 `release()` 交出锁之前因孩子先退出而被提前抢锁）。"""
        self._retain_lock_on_release = True
        if not self._acquired or self.info is None:
            return
        cpid = int(child_pid or self.info.child_pid or 0)
        cct = self.info.child_process_create_time
        if cpid > 0 and (cpid != self.info.child_pid or cct <= 0):
            cct = get_process_create_time(cpid)
        updated = replace(
            self.info,
            child_pid=cpid,
            child_process_create_time=cct,
            child_state='unconfirmed_exit',
            retained_for_child_exit=False,
        )
        try:
            _write_lock_atomic_replace(self.lock_path, updated)
            self.info = updated
        except OSError:
            # 即使此时锁文件不可写，原盘面上仍保留 `launching` 或 `running`，且 `_retain_lock_on_release=True` 保证绝不删锁
            self.info = updated

    def clear_child_process(self) -> None:
        """仅在确认子进程已完全退出后清除子进程记录；若写回锁文件失败则保留保护锁以防误放行。"""
        if not self._acquired or self.info is None:
            return
        if self.info.child_pid == 0 and self.info.child_state == 'none' and not self.info.retained_for_child_exit:
            return
        updated = replace(
            self.info,
            child_pid=0,
            child_process_create_time=0,
            child_state='none',
            child_command_summary='',
            retained_for_child_exit=False,
        )
        try:
            _write_lock_atomic_replace(self.lock_path, updated)
            self.info = updated
        except OSError:
            self._retain_lock_on_release = True

    def release(self) -> None:
        if not self._acquired:
            return
        # P1-04 / P1-B：仅在宿主完成全部收尾并显式调用 release() 后，若仍存在退出状态未确认的 SVN 子进程，
        # 才将锁文件原子切换为 `retained_for_child_exit=True`（宿主已交出锁、仅等待子进程退出）且不删除锁文件！
        if self._retain_lock_on_release or (self.info is not None and self.info.child_state != 'none'):
            if self.info is not None:
                cpid = int(self.info.child_pid or 0)
                cct = self.info.child_process_create_time
                if cpid > 0 and cct <= 0:
                    cct = get_process_create_time(cpid)
                handoff = replace(
                    self.info,
                    child_pid=cpid,
                    child_process_create_time=cct,
                    child_state='unconfirmed_exit' if self.info.child_state != 'launching' else 'launching',
                    retained_for_child_exit=True,
                )
                try:
                    _write_lock_atomic_replace(self.lock_path, handoff)
                    self.info = handoff
                except OSError:
                    self.info = handoff
            self._acquired = False
            return
        self._acquired = False
        my_nonce = self.info.lock_nonce if self.info is not None else ''
        try:
            cur, _ = read_wc_lock(self.wc_path, tasks_dir=self.tasks_dir)
            if cur is None:
                return
            if cur.retained_for_child_exit or cur.child_state != 'none':
                return
            if (my_nonce and cur.lock_nonce == my_nonce) or (
                not my_nonce and cur.task_id == self.task_id and cur.pid == os.getpid()
            ):
                os.unlink(self.lock_path)
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def __enter__(self) -> TaskLockInfo:
        return self.acquire(allow_reclaim_stale=False)

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


def release_stale_wc_lock(
    wc_path: str,
    *,
    tasks_dir: str | None = None,
    process_liveness_checker=None,
) -> tuple[bool, str]:
    """安全清理确认已退出进程的残留锁；若原宿主/子进程存活或状态未知则拒绝清理。"""
    existing, corrupt_err = read_wc_lock(wc_path, tasks_dir=tasks_dir)
    if corrupt_err:
        return False, corrupt_err
    if existing is None:
        return True, '无残留任务锁'
    owner_state, reason = inspect_lock_owner_state(existing, process_state_checker=process_liveness_checker)
    if owner_state != 'exited':
        return False, f'原操作状态为 {owner_state}（{reason}），禁止释放锁'

    reclaim_path = f'{existing.lock_file}.reclaim'
    try:
        rfd = os.open(reclaim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(rfd)
    except FileExistsError:
        return False, '另一恢复操作正在处理该任务锁，已中止释放'
    except OSError as exc:
        return False, f'无法串行化锁释放：{exc}'

    try:
        cur, cur_err = read_wc_lock(wc_path, tasks_dir=tasks_dir)
        if cur_err:
            return False, cur_err
        if cur is None:
            return True, '无残留任务锁'
        if existing.lock_nonce and cur.lock_nonce != existing.lock_nonce:
            return False, '锁已被另一任务接管，拒绝释放新锁'
        re_state, re_reason = inspect_lock_owner_state(cur, process_state_checker=process_liveness_checker)
        if re_state != 'exited':
            return False, f'复核期间原操作状态为 {re_state}（{re_reason}），禁止释放锁'
        os.unlink(cur.lock_file)
        return True, f'已释放异常退出任务 {cur.task_id} 的残留锁'
    except FileNotFoundError:
        return True, '残留任务锁已清理'
    except OSError as exc:
        return False, f'释放残留锁失败：{exc}'
    finally:
        try:
            os.unlink(reclaim_path)
        except OSError:
            pass


def run_guarded_nonrecursive_revert(
    wc_root: str,
    rel_path: str,
    *,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
    task_lock: WorkingCopyTaskLock | None = None,
) -> SvnCommandResult:
    """执行受严格约束的单路径非递归 `svn revert --depth empty <target@>`。

    - 统一经 `resolve_safe_wc_path` 核验真实路径与符号链接/目录联接隔离；
    - 统一经 `format_peg_target` 转义路径中的 `@` 字符（避免 `A@` 被 SVN 解析为 `A`）；
    - 绝对禁止 `-R` / `--recursive` / `--depth infinity|files|immediates`；
    - 执行期间将子 `svn` 进程 PID 注册到独占锁文件，结束后清除。
    """
    norm_rel, target_abs = resolve_safe_wc_path(wc_root, rel_path)
    abs_root = os.path.abspath(str(wc_root or '').strip())
    peg_safe_target = format_peg_target(target_abs)

    args = ['revert', '--depth', 'empty', peg_safe_target]
    subcmd = args[0].lower()
    if subcmd not in ALLOWED_STAGE3A_WRITE_SUBCOMMANDS:
        raise CodeMergeSvnError(f'Stage 3A 受限写入通道拒绝执行命令：{subcmd}')
    if any(tok in _FORBIDDEN_RECURSIVE_FLAGS for tok in args):
        raise CodeMergeSvnError('严禁在精准回滚中使用递归还原参数（-R / --recursive）。')
    if '--depth' not in args or args[args.index('--depth') + 1] != 'empty':
        raise CodeMergeSvnError('精准回滚必须显式使用 `--depth empty`。')

    if cancel_token is not None and cancel_token.cancelled:
        raise CodeMergeSvnError('操作已取消。')

    svn_exe = svn_binary()
    cmd = [svn_exe, '--non-interactive', *args]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    env = os.environ.copy()
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'

    # P1-04：启动子进程之前先持久化 `launching` 状态；写锁失败则绝不启动子进程
    if task_lock is not None:
        try:
            task_lock.mark_child_launching(f'svn revert --depth empty {norm_rel or "<root>"}')
        except OSError as exc:
            raise CodeMergeSvnError(
                f'启动前持久化子进程保护状态失败，已拒绝启动 SVN 命令：{redact_sensitive_text(str(exc))}',
                command=tuple(cmd),
            ) from exc

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=abs_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
    except OSError as exc:
        if task_lock is not None:
            task_lock.clear_child_process()
        raise CodeMergeSvnError(f'启动受限 SVN 回滚命令失败：{redact_sensitive_text(str(exc))}') from exc

    child_exited_confirmed = False
    stdout_bytes = b''
    stderr_bytes = b''
    try:
        if task_lock is not None:
            try:
                task_lock.register_child_process(proc.pid)
            except OSError as exc:
                # 登记 PID 落盘失败：立即尝试终止并等待已启动子进程，未确认退出前绝不释放保护锁！
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    pass
                child_exited_confirmed = (proc.poll() is not None)
                suffix = '子进程已确认终止' if child_exited_confirmed else '子进程退出状态未确认，保护锁已持续保留'
                raise CodeMergeSvnError(
                    f'登记 SVN 子进程保护锁失败（{suffix}）：{redact_sensitive_text(str(exc))}',
                    command=tuple(cmd),
                ) from exc

        if cancel_token is not None:
            cancel_token.register_process(proc)
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout)
            child_exited_confirmed = (proc.poll() is not None)
        except subprocess.TimeoutExpired as exc:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            child_exited_confirmed = (proc.poll() is not None)
            suffix = '超时子进程已终止' if child_exited_confirmed else '超时子进程退出状态未确认，已保留工作副本保护锁禁止并发操作'
            raise CodeMergeSvnError(
                f'精准回滚命令超时（>{timeout}s，{suffix}）：svn revert --depth empty {norm_rel or "<root>"}',
                command=tuple(cmd),
            ) from exc
        except Exception:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    pass
            child_exited_confirmed = (proc.poll() is not None)
            raise
    finally:
        if cancel_token is not None:
            try:
                cancel_token.unregister_process(proc)
            except Exception:
                pass
        if task_lock is not None:
            if child_exited_confirmed:
                task_lock.clear_child_process()
            else:
                task_lock.mark_child_unconfirmed_exit(proc.pid)

    if cancel_token is not None and cancel_token.cancelled:
        raise CodeMergeSvnError('回滚操作已取消。')

    raw_stdout = stdout_bytes or b''
    raw_stderr = stderr_bytes or b''
    res = SvnCommandResult(
        command=tuple(cmd),
        returncode=proc.returncode,
        stdout_bytes=raw_stdout,
        stderr_bytes=raw_stderr,
        stdout_text=decode_diagnostic_bytes(raw_stdout),
        stderr_text=redact_sensitive_text(decode_diagnostic_bytes(raw_stderr).strip()),
    )
    if res.returncode != 0:
        err_msg = redact_sensitive_text(res.stderr_text or res.stdout_text.strip() or f'退出码 {res.returncode}')
        raise CodeMergeSvnError(
            f'单路径非递归还原失败（{norm_rel or "<root>"}）：{err_msg}',
            returncode=res.returncode,
            command=res.command,
            stderr_text=err_msg,
            stdout_text=res.stdout_text,
        )
    return res


def is_stage3b_execution_enabled() -> bool:
    """动态读取 Stage 3B 实际写入门禁开关，确保守卫、执行器与界面统一受控。"""
    from tools.code_merge import rollback as _rollback_mod
    return bool(getattr(_rollback_mod, 'STAGE3B_EXECUTION_ENABLED', False))


def detect_leftover_conflict_markers(file_path: str) -> tuple[int, ...]:
    """按行首结构检测残留 SVN 冲突标记（兼容任意编码，绝不误判 `// =======` 注释分隔线）。"""
    try:
        raw = open(file_path, 'rb').read()
    except OSError as exc:
        raise CodeMergeSvnError(f'无法读取文件以检测冲突标记：{redact_sensitive_text(str(exc))}') from exc
    hit_lines: list[int] = []
    for idx, line_bytes in enumerate(raw.split(b'\n'), start=1):
        if _CONFLICT_MARKER_LINE_RE.match(line_bytes):
            hit_lines.append(idx)
    return tuple(hit_lines)


def _run_guarded_write_subprocess(
    *,
    wc_root: str,
    args: list[str],
    allowed_subcommands: frozenset[str],
    summary_label: str,
    timeout: int = 120,
    cancel_token: SvnCancelToken | None = None,
    task_lock: WorkingCopyTaskLock | None = None,
) -> SvnCommandResult:
    """受控 SVN 写子进程执行器（复用独占锁 PID 登记、超时强杀保留锁与输出脱敏）。"""
    if not args:
        raise CodeMergeSvnError('SVN 受限写入命令为空。')
    subcmd = str(args[0]).strip().lower()
    if subcmd in _FORBIDDEN_WRITE_SUBCOMMANDS or subcmd not in allowed_subcommands:
        raise CodeMergeSvnError(f'受限写入通道拒绝执行子命令：{subcmd}')
    if cancel_token is not None and cancel_token.cancelled:
        raise CodeMergeSvnError('操作已取消。')

    abs_root = os.path.abspath(str(wc_root or '').strip())
    svn_exe = svn_binary()
    cmd = [svn_exe, '--non-interactive', *args]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    env = os.environ.copy()
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'

    if task_lock is not None:
        try:
            task_lock.mark_child_launching(summary_label)
        except OSError as exc:
            raise CodeMergeSvnError(
                f'启动前持久化子进程保护状态失败，已拒绝启动 SVN 命令：{redact_sensitive_text(str(exc))}',
                command=tuple(cmd),
            ) from exc

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=abs_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
    except OSError as exc:
        if task_lock is not None:
            task_lock.clear_child_process()
        raise CodeMergeSvnError(f'启动受限 SVN 命令失败：{redact_sensitive_text(str(exc))}') from exc

    child_exited_confirmed = False
    stdout_bytes = b''
    stderr_bytes = b''
    try:
        if task_lock is not None:
            try:
                task_lock.register_child_process(proc.pid)
            except OSError as exc:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    pass
                child_exited_confirmed = (proc.poll() is not None)
                suffix = '子进程已确认终止' if child_exited_confirmed else '子进程退出状态未确认，保护锁已持续保留'
                raise CodeMergeSvnError(
                    f'登记 SVN 子进程保护锁失败（{suffix}）：{redact_sensitive_text(str(exc))}',
                    command=tuple(cmd),
                ) from exc

        if cancel_token is not None:
            cancel_token.register_process(proc)
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout)
            child_exited_confirmed = (proc.poll() is not None)
        except subprocess.TimeoutExpired as exc:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            child_exited_confirmed = (proc.poll() is not None)
            suffix = '超时子进程已终止' if child_exited_confirmed else '超时子进程退出状态未确认，已保留工作副本保护锁禁止并发操作'
            raise CodeMergeSvnError(
                f'受限 SVN 写命令超时（>{timeout}s，{suffix}）：{summary_label}',
                command=tuple(cmd),
            ) from exc
        except Exception:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    pass
            child_exited_confirmed = (proc.poll() is not None)
            raise
    finally:
        if cancel_token is not None:
            try:
                cancel_token.unregister_process(proc)
            except Exception:
                pass
        if task_lock is not None:
            if child_exited_confirmed:
                task_lock.clear_child_process()
            else:
                task_lock.mark_child_unconfirmed_exit(proc.pid)

    if cancel_token is not None and cancel_token.cancelled:
        raise CodeMergeSvnError('写入操作已取消。')

    raw_stdout = stdout_bytes or b''
    raw_stderr = stderr_bytes or b''
    res = SvnCommandResult(
        command=tuple(cmd),
        returncode=proc.returncode,
        stdout_bytes=raw_stdout,
        stderr_bytes=raw_stderr,
        stdout_text=decode_diagnostic_bytes(raw_stdout),
        stderr_text=redact_sensitive_text(decode_diagnostic_bytes(raw_stderr).strip()),
    )
    if res.returncode != 0:
        err_msg = redact_sensitive_text(res.stderr_text or res.stdout_text.strip() or f'退出码 {res.returncode}')
        raise CodeMergeSvnError(
            f'受限 SVN 写命令失败（{summary_label}）：{err_msg}',
            returncode=res.returncode,
            command=res.command,
            stderr_text=err_msg,
            stdout_text=res.stdout_text,
        )
    return res


def run_guarded_native_merge(
    wc_root: str,
    source_url: str,
    *,
    source_peg_rev: int,
    source_revisions: tuple[int, ...],
    timeout: int = 180,
    cancel_token: SvnCancelToken | None = None,
    task_lock: WorkingCopyTaskLock | None = None,
) -> SvnCommandResult:
    """执行 Stage 3B 受控原生合并：`svn --non-interactive merge --accept postpone (-c r | -r prev:end) <url@peg> <wc>`。"""
    if not is_stage3b_execution_enabled():
        raise CodeMergeSvnError('Stage 3B 实际合并写入门禁当前处于关闭状态（STAGE3B_EXECUTION_ENABLED = False）。')
    try:
        canon_url = canonical_svn_url(source_url)
    except ValueError as exc:
        raise CodeMergeSvnError(f'源分支地址不合法：{redact_sensitive_text(str(exc))}') from exc
    peg = int(source_peg_rev)
    if peg <= 0:
        raise CodeMergeSvnError('native_merge 必须指定合法的正整数 source_peg_rev。')
    revs = tuple(int(r) for r in source_revisions)
    if not revs or any(r <= 0 for r in revs) or revs != tuple(sorted(set(revs))):
        raise CodeMergeSvnError(f'native_merge 修订号集合非法：{source_revisions}')
    if len(revs) == 1:
        rev_args = ['-c', str(revs[0])]
        rev_desc = f'-c {revs[0]}'
    else:
        for idx in range(1, len(revs)):
            if revs[idx] != revs[idx - 1] + 1:
                raise CodeMergeSvnError(f'native_merge 批次必须为连续修订号，拒绝跨未选修订区间：{revs}')
        rev_args = ['-r', f'{revs[0] - 1}:{revs[-1]}']
        rev_desc = f'-r {revs[0] - 1}:{revs[-1]}'

    _norm_root, abs_root = resolve_safe_wc_path(wc_root, '')
    peg_source = f'{canon_url}@{peg}'
    args = ['merge', '--accept', 'postpone', *rev_args, peg_source, abs_root]
    if any(tok in _FORBIDDEN_MERGE_FLAGS for tok in args):
        raise CodeMergeSvnError('native_merge 包含禁止参数。')
    if args.count('--accept') != 1 or args[args.index('--accept') + 1] != 'postpone':
        raise CodeMergeSvnError('native_merge 必须且仅能使用 `--accept postpone`。')

    return _run_guarded_write_subprocess(
        wc_root=abs_root,
        args=args,
        allowed_subcommands=ALLOWED_STAGE3B_WRITE_SUBCOMMANDS,
        summary_label=f'svn merge --accept postpone {rev_desc}',
        timeout=timeout,
        cancel_token=cancel_token,
        task_lock=task_lock,
    )


def run_guarded_text_conflict_resolve(
    wc_root: str,
    rel_path: str,
    *,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
    task_lock: WorkingCopyTaskLock | None = None,
) -> SvnCommandResult:
    """仅对纯文本冲突且无残留行首冲突标记的单文件执行 `svn --non-interactive resolve --accept working --depth empty <file@>`。"""
    if not is_stage3b_execution_enabled():
        raise CodeMergeSvnError('Stage 3B 实际合并写入门禁当前处于关闭状态（STAGE3B_EXECUTION_ENABLED = False）。')
    norm_rel, target_abs = resolve_safe_wc_path(wc_root, rel_path)
    if not norm_rel:
        raise CodeMergeSvnError('拒绝在工作副本根目录执行 `svn resolve`。')
    if not os.path.isfile(target_abs):
        raise CodeMergeSvnError(f'目标冲突文件不存在或不是普通文件：{norm_rel}')

    entry = get_single_path_status_entry(wc_root, norm_rel, cancel_token=cancel_token)
    if entry is None:
        raise CodeMergeSvnError(f'无法核实目标路径 SVN 冲突状态：{norm_rel}')
    if entry.wc_tree_conflicted:
        raise CodeMergeSvnError(f'目录树冲突必须转人工处理，禁止自动执行 svn resolve：{norm_rel}')
    if entry.wc_props == 'conflicted':
        raise CodeMergeSvnError(f'属性冲突（.prej）必须转人工处理，禁止自动执行 svn resolve：{norm_rel}')
    if entry.wc_item != 'conflicted':
        raise CodeMergeSvnError(f'目标文件当前并非纯文本冲突（status={entry.wc_item}），拒绝执行 svn resolve：{norm_rel}')

    marker_lines = detect_leftover_conflict_markers(target_abs)
    if marker_lines:
        raise CodeMergeSvnError(
            f'目标文件仍存在行首残留冲突标记（第 {", ".join(str(x) for x in marker_lines[:6])} 行），禁止标记已解决：{norm_rel}'
        )

    args = ['resolve', '--accept', 'working', '--depth', 'empty', format_peg_target(target_abs)]
    if any(tok in _FORBIDDEN_RECURSIVE_FLAGS for tok in args):
        raise CodeMergeSvnError('严禁在冲突标记解决中使用递归参数。')
    if args.count('--accept') != 1 or args[args.index('--accept') + 1] != 'working':
        raise CodeMergeSvnError('单文件纯文本冲突解决必须且仅能使用 `--accept working`。')
    if args.count('--depth') != 1 or args[args.index('--depth') + 1] != 'empty':
        raise CodeMergeSvnError('单文件纯文本冲突解决必须显式使用 `--depth empty`。')

    return _run_guarded_write_subprocess(
        wc_root=wc_root,
        args=args,
        allowed_subcommands=ALLOWED_STAGE3B_WRITE_SUBCOMMANDS,
        summary_label=f'svn resolve --accept working --depth empty {norm_rel}',
        timeout=timeout,
        cancel_token=cancel_token,
        task_lock=task_lock,
    )
