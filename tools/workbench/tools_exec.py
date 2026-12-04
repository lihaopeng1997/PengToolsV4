# -*- coding: utf-8 -*-
"""Workspace execution tools: sandboxed pytest and non-interactive SVN."""

from __future__ import annotations

import re
import shlex

from .sandbox import (
    _normalize_workspace_relative_path,
    _resolve_workspace_python,
    _run_cancelable_subprocess,
    space_or_root,
    validate_path,
)

_PYTEST_SAFE_EXACT_FLAGS = frozenset({
    '-v', '-vv', '-q', '--no-header', '--tb=short', '--tb=line', '--tb=no', '--tb=auto',
})
_PYTEST_SAFE_INT_PREFIXES = ('--maxfail=', '--durations=')


def _run_test_impl(args: str, workspace_dir: str, *, cancel_cb=None) -> dict:
    """在工作文件夹内运行 pytest 命令（白名单参数 + 路径沙箱 + 可取消子进程）。"""
    raw_args = str(args or '').strip()
    if not raw_args:
        return {'ok': False, 'error': 'pytest 参数不能为空'}

    if re.search(r'[\;\|\&\`\$\(\)\{\}\<\>]', raw_args):
        return {'ok': False, 'error': '禁止的 shell 元字符'}

    try:
        raw_tokens = shlex.split(raw_args, posix=False)
    except ValueError:
        return {'ok': False, 'error': 'pytest 参数引号未闭合'}
    tokens: list[str] = []
    for item in raw_tokens:
        if len(item) >= 2 and item[0] == item[-1] and item[0] in ('"', "'"):
            item = item[1:-1]
        if item:
            tokens.append(item)
    if not tokens:
        return {'ok': False, 'error': 'pytest 参数不能为空'}

    for tok in tokens:
        if tok.startswith('-'):
            if tok in _PYTEST_SAFE_EXACT_FLAGS:
                continue
            matched_prefix = next((p for p in _PYTEST_SAFE_INT_PREFIXES if tok.startswith(p)), '')
            if matched_prefix:
                suffix = tok[len(matched_prefix):]
                if suffix.isdigit() and int(suffix) <= 100:
                    continue
            return {'ok': False, 'code': 'POLICY_DENIED', 'error': f'禁止的参数: {tok}'}
        file_part = tok.split('::', 1)[0].strip()
        if not file_part:
            return {'ok': False, 'code': 'POLICY_DENIED', 'error': f'无效的测试目标: {tok}'}
        normalized_part = _normalize_workspace_relative_path(file_part, workspace_dir, allow_root_slash=True)
        ok_path, _resolved_path, err_path = validate_path(normalized_part or file_part, workspace_dir)
        if not ok_path:
            return {'ok': False, 'code': 'POLICY_DENIED', 'error': f'禁止的测试路径: {err_path}'}

    python_exe = _resolve_workspace_python(workspace_dir)
    if not python_exe:
        return {
            'ok': False,
            'error': '未找到可用的 Python 解释器，请在工作区配置虚拟环境（.venv）或安装 Python 后重试',
        }

    run_res = _run_cancelable_subprocess(
        [python_exe, '-m', 'pytest'] + tokens,
        cwd=workspace_dir,
        timeout=120,
        cancel_cb=cancel_cb,
    )
    if run_res.get('cancelled'):
        return {'ok': False, 'code': 'CANCELLED', 'error': '测试已取消'}
    if run_res.get('timed_out'):
        return {'ok': False, 'error': '测试超时（120s）'}
    if run_res.get('returncode') is None:
        return {'ok': False, 'error': f'执行失败: {run_res.get("error") or "未知错误"}'}
    return {
        'ok': bool(run_res.get('ok')),
        'returncode': run_res.get('returncode'),
        'stdout': str(run_res.get('stdout') or '')[-3000:],
        'stderr': str(run_res.get('stderr') or '')[-1500:],
    }


def _run_svn_impl(
    operation: str,
    workspace_dir: str,
    message: str = '',
    paths: str = '',
    *,
    confirm_cb=None,
    cancel_cb=None,
) -> dict:
    """SVN 只读操作或提交。始终附加 --non-interactive 与 stdin=DEVNULL。"""
    if operation not in ('status', 'diff', 'commit'):
        return {'ok': False, 'error': f'未知 SVN 操作: {operation}'}

    target = space_or_root(paths, workspace_dir)
    if not target:
        return {'ok': False, 'error': 'SVN 路径必须位于当前工作区内'}
    if cancel_cb and cancel_cb():
        return {'ok': False, 'error': '任务已取消'}

    def _svn_run(args: list) -> dict:
        run_res = _run_cancelable_subprocess(
            ['svn', '--non-interactive'] + list(args),
            cwd=workspace_dir,
            timeout=60,
            cancel_cb=cancel_cb,
        )
        if run_res.get('cancelled'):
            return {'ok': False, 'cancelled': True, 'error': 'SVN 命令已取消'}
        if run_res.get('timed_out'):
            return {'ok': False, 'error': 'SVN 命令超时（60s）'}
        if run_res.get('returncode') is None:
            return {'ok': False, 'error': f'SVN 命令失败: {run_res.get("error") or "未知错误"}'}
        return {
            'ok': bool(run_res.get('ok')),
            'returncode': run_res.get('returncode'),
            'stdout': str(run_res.get('stdout') or ''),
            'stderr': str(run_res.get('stderr') or '')[-2000:],
        }

    if operation == 'status':
        r = _svn_run(['status', target])
        if not r.get('ok'):
            err = r.get('error') or r.get('stderr', '').strip()[:1000] or 'svn status 失败'
            return {'ok': False, 'operation': 'status', 'error': err}
        lines = [l for l in r.get('stdout', '').splitlines() if l.strip()]
        return {'ok': True, 'operation': 'status',
                'output': '\n'.join(lines) if lines else '工作副本干净，无本地改动'}
    elif operation == 'diff':
        r = _svn_run(['diff', target])
        if not r.get('ok'):
            err = r.get('error') or r.get('stderr', '').strip()[:1000] or 'svn diff 失败'
            return {'ok': False, 'operation': 'diff', 'error': err}
        return {'ok': True, 'operation': 'diff', 'output': r.get('stdout', '')}
    else:
        if not message:
            return {'ok': False, 'error': 'commit 必须提供 message'}
        if confirm_cb is None:
            return {'ok': False, 'operation': 'commit', 'error': 'SVN 提交需要用户确认'}
        before = _svn_run(['diff', target])
        if not before.get('ok'):
            return {'ok': False, 'operation': 'commit', 'error': '无法读取完整 SVN 差异，拒绝提交'}
        diff_text = before.get('stdout', '')
        if cancel_cb and cancel_cb():
            return {'ok': False, 'operation': 'commit', 'error': '任务已取消'}
        title = '确认 SVN 提交'
        preview = f"SVN 提交\nmessage: {message}\n路径: {target}\n完整差异：\n{diff_text or '（无差异）'}"
        try:
            confirmed = bool(confirm_cb(title, preview))
        except Exception:
            confirmed = False
        if not confirmed:
            return {'ok': False, 'code': 'USER_DECLINED_ACTION', 'operation': 'commit', 'error': '用户取消 SVN 提交'}
        if cancel_cb and cancel_cb():
            return {'ok': False, 'operation': 'commit', 'error': '任务已取消，未提交 SVN'}
        current = _svn_run(['diff', target])
        if not current.get('ok') or current.get('stdout', '') != diff_text:
            return {'ok': False, 'operation': 'commit', 'error': '确认后 SVN 差异已变化，拒绝提交'}
        if cancel_cb and cancel_cb():
            return {'ok': False, 'operation': 'commit', 'error': '任务已取消，未提交 SVN'}
        r = _svn_run(['commit', '-m', message, target])
        if not r.get('ok'):
            err = r.get('error') or r.get('stderr', '').strip()[:1000] or 'svn commit 失败'
            return {'ok': False, 'operation': 'commit', 'error': err,
                    'returncode': r.get('returncode')}
        return {'ok': True, 'operation': 'commit', 'output': r.get('stdout', '')[:3000],
                'returncode': r.get('returncode')}
