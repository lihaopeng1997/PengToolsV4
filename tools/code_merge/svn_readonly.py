# -*- coding: utf-8 -*-
"""AI 代码合并专用 SVN 只读原始通道。

与 tools/svn_workspace.py 解耦：
1. 严格分离 stdout 与 stderr 字节流，绝不对 stdout 做 strip 或合并错误流；
2. 仅允许白名单内的只读 SVN 子命令（info/log/diff/cat/status/proplist/propget/list/mergeinfo/--version）；
3. 查询失败一律显式抛出 CodeMergeSvnError，绝不把失败静默当作空结果或已同步；
4. 保留工作副本根目录与目录项状态，独立解析远端内容与属性变化。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlparse, urlsplit, urlunsplit

from tools.code_merge.models import (
    SvnBranchLineage,
    SvnChangedPath,
    SvnClientInfo,
    SvnCommandResult,
    SvnLineageSegment,
    SvnLogEntry,
    SvnPropertyValue,
    SvnStatusEntry,
    SvnTargetInfo,
    SvnWorkingCopySnapshot,
)

# Stage 1 严格只读白名单：禁止通过本模块执行任何写操作（merge/update/commit/revert/resolve/...）
_READONLY_SUBCOMMANDS = frozenset({
    '--version',
    'info',
    'log',
    'diff',
    'cat',
    'status',
    'proplist',
    'propget',
    'list',
    'mergeinfo',
})

_LOCAL_DIRTY_ITEMS = frozenset({
    'modified',
    'added',
    'deleted',
    'replaced',
    'missing',
    'conflicted',
    'obstructed',
    'incomplete',
})

_ALLOWED_SCHEMES = frozenset({'http', 'https', 'svn', 'svn+ssh', 'file'})


class CodeMergeSvnError(RuntimeError):
    """SVN 只读通道异常，携带原始命令与 stderr 诊断信息。"""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        command: tuple[str, ...] = (),
        stderr_text: str = '',
        stdout_text: str = '',
    ):
        super().__init__(message)
        self.returncode = returncode
        self.command = tuple(command)
        self.stderr_text = stderr_text
        self.stdout_text = stdout_text


class SvnCancelToken:
    """线程安全的只读 SVN 进程取消令牌，供界面关闭或切换上下文时中止挂起查询。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._processes: set[subprocess.Popen] = set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def register_process(self, proc: subprocess.Popen) -> None:
        terminate_now = False
        with self._lock:
            if self._event.is_set():
                terminate_now = True
            else:
                self._processes.add(proc)
        if terminate_now:
            self._terminate_proc(proc)

    def unregister_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._processes.discard(proc)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            procs = list(self._processes)
        for proc in procs:
            self._terminate_proc(proc)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass


_EMBEDDED_URL_RE = re.compile(r"(?i)\b(?:svn\+ssh|svn|https?|file)://[^\s'\"<>)\]}]+")
_SCHEMELESS_CRED_RE = re.compile(
    r"(?P<pre>^|[\s'\"(<\[])[^\s:/@'\"<>]+:[^\s/@'\"<>]+@(?P<rest>[^\s'\"<>)\]}]+)"
)
_SCHEMELESS_QUERY_FRAG_RE = re.compile(
    r"(?P<pre>^|[\s'\"(<\[])(?P<base>[^\s'\"<>)\]}]+?)(?P<qf>[?#][^\s'\"<>)\]}]+)"
)


def _strip_schemeless_sensitive(token: str) -> str:
    """对缺少协议头的残缺/相对路径地址执行凭据、查询参数与片段脱敏（含 // 前导斜杠形态）。"""
    cleaned = re.sub(r'[?#].*$', '', str(token or '').strip())
    # 同步处理前导斜杠（如 //user:pass@host/path），剥离任意前导凭据段
    prefix_match = re.match(r'^([/\\]*)(.*)$', cleaned)
    leading = prefix_match.group(1) if prefix_match else ''
    body = prefix_match.group(2) if prefix_match else cleaned
    if '@' in body:
        first_part, *rest = body.split('/', 1)
        if '@' in first_part:
            host_only = first_part.rsplit('@', 1)[-1]
            cleaned = f'{leading}***@{host_only}' + (f'/{rest[0]}' if rest else '')
    return cleaned


def redact_svn_url(url: str) -> str:
    """脱敏单个 SVN 地址（含残缺/无协议头地址）中的凭据、查询参数与片段。"""
    text = str(url or '').strip()
    if not text:
        return ''
    try:
        parsed = urlsplit(text)
    except ValueError:
        cleaned = re.sub(r'://[^/@\s]+@', '://***@', text)
        return _strip_schemeless_sensitive(cleaned)
    if not parsed.scheme or parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        return _strip_schemeless_sensitive(text)
    netloc = parsed.netloc or ''
    if parsed.scheme.lower() != 'file' and '@' in netloc:
        host_part = netloc.rsplit('@', 1)[-1]
        netloc = f'***@{host_part}'
    return urlunsplit((parsed.scheme, netloc, parsed.path, '', ''))


def redact_sensitive_text(text: str) -> str:
    """脱敏任意错误消息或日志文本中嵌入的完整或残缺地址凭据、查询参数与片段。"""
    raw = str(text or '')
    if not raw:
        return ''

    def _replace_url(match: re.Match[str]) -> str:
        token = match.group(0)
        trimmed = token.rstrip('.,;:!?)')
        suffix = token[len(trimmed):]
        return redact_svn_url(trimmed) + suffix

    redacted = _EMBEDDED_URL_RE.sub(_replace_url, raw)
    redacted = _SCHEMELESS_CRED_RE.sub(
        lambda m: f"{m.group('pre')}***@{_strip_schemeless_sensitive(m.group('rest'))}",
        redacted,
    )

    def _replace_qf(match: re.Match[str]) -> str:
        pre = match.group('pre')
        base = match.group('base')
        qf = match.group('qf')
        # 仅对路径/地址形态（含 / \ . 或 ?k=v）剥离参数与片段，保留普通自然语言标点
        if ('/' in base or '\\' in base or '.' in base or '=' in qf or qf.startswith('#')):
            return f'{pre}{base}'
        return match.group(0)

    redacted = _SCHEMELESS_QUERY_FRAG_RE.sub(_replace_qf, redacted)
    return redacted


def _url_contains_credentials(url: str) -> bool:
    try:
        parsed = urlsplit(str(url or ''))
    except ValueError:
        return '@' in str(url or '')
    if parsed.scheme.lower() == 'file':
        return False
    return bool(parsed.username is not None or parsed.password is not None or '@' in (parsed.netloc or ''))


def _url_contains_query_or_fragment(url: str) -> bool:
    text = str(url or '')
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ('?' in text) or ('#' in text)
    return bool(parsed.query or parsed.fragment or '?' in text or '#' in text)


def svn_binary() -> str:
    """定位本机 svn 命令行可执行文件。"""
    path = shutil.which('svn')
    if not path:
        raise CodeMergeSvnError(
            '未找到 SVN 命令行。请先安装 TortoiseSVN 并勾选 command line client tools。'
        )
    return path


def decode_diagnostic_bytes(data: bytes) -> str:
    """仅用于错误消息与展示文本解码；原始文件内容与 diff 请保留 bytes。"""
    if not data:
        return ''
    for encoding in ('utf-8', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace')


def decode_preview_bytes(data: bytes) -> tuple[str, str]:
    """将原始字节解码为只读预览文本，返回 (text, detected_encoding)。"""
    if not data:
        return '', 'utf-8'
    if data.startswith(b'\xef\xbb\xbf'):
        try:
            return data.decode('utf-8-sig'), 'utf-8-sig'
        except UnicodeDecodeError:
            pass
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return data.decode('utf-16'), 'utf-16'
        except UnicodeDecodeError:
            pass
    for encoding in ('utf-8', 'gb18030'):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace'), 'utf-8(replace)'


def normalize_svn_url(url: str) -> str:
    """规范化用户粘贴的 SVN 地址，保留路径段内空格与 Windows file:/// 盘符三斜杠。"""
    value = str(url or '').replace('\ufeff', '').replace('\u200b', '').strip()
    value = value.translate(str.maketrans({
        '：': ':',
        '／': '/',
        '＼': '\\',
        '＂': '"',
        '＇': "'",
    }))
    value = value.strip('\'"“”‘’「」『』')
    value = re.sub(r'[\r\n\t]+', '', value)
    value = value.replace('\\', '/')
    value = re.sub(r'\s*:\s*/\s*/\s*', '://', value)
    value = re.sub(r'(://)\s+', r'\1', value)
    value = re.sub(r'\s*/\s*', '/', value)
    match = re.match(r'^(svn\+ssh|svn|https|http|file)(?::/*)?(.*)$', value, re.I)
    if match:
        scheme = match.group(1).lower()
        rest = match.group(2).lstrip('/')
        prefix = ':///' if scheme == 'file' else '://'
        value = f'{scheme}{prefix}{rest}'
    return value.rstrip('/')


def validate_svn_url(url: str) -> str:
    """校验 SVN 地址合法性并返回规范化地址；显式拒绝凭据、查询参数与片段。"""
    raw = str(url or '').strip()
    value = normalize_svn_url(raw)
    if _url_contains_credentials(value) or _url_contains_credentials(raw):
        raise ValueError(
            'SVN 地址禁止包含用户名或密码等凭据信息，请移除凭据后重试。'
        )
    if _url_contains_query_or_fragment(value) or _url_contains_query_or_fragment(raw):
        raise ValueError(
            'SVN 地址禁止包含查询参数（?）或片段（#），请移除后重试。'
        )
    parsed = urlparse(value)
    scheme = (parsed.scheme or '').lower()
    if scheme not in _ALLOWED_SCHEMES:
        shown = redact_svn_url(raw)[:120] or '（空）'
        raise ValueError(
            f'无效的 SVN 地址（仅支持 svn://、svn+ssh://、http://、https://、file:///）：{shown}'
        )
    if scheme == 'file':
        if not parsed.path or parsed.path == '/':
            raise ValueError(f'无效的 file:/// SVN 地址：{redact_svn_url(raw)[:120]}')
    else:
        if not parsed.netloc:
            raise ValueError(f'SVN 地址缺少主机名：{redact_svn_url(raw)[:120]}')
    return value


def encode_svn_url_for_cli(url: str) -> str:
    """将 IRI 转为 SVN CLI 接受的 URI（空格/中文编码，不二次编码 %XX）。"""
    parsed = urlsplit(str(url or ''))
    path = quote(unquote(parsed.path), safe='/%:')
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def canonical_svn_url(url: str) -> str:
    """生成用于相等性比对的规范 SVN 地址（统一 scheme/host 大小写、解码路径与 Windows 盘符大小写）。"""
    clean = validate_svn_url(url)
    parsed = urlsplit(clean)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = unquote(parsed.path).rstrip('/')
    if scheme == 'file' and re.match(r'^/[A-Za-z]:(/|$)', path):
        path = '/' + path[1].upper() + path[2:]
    return urlunsplit((scheme, netloc, path, '', ''))


def normalize_repo_rel_path(path: str) -> str:
    """将 SVN relative-url（如 ^/proj/dev）或仓库路径统一为前导 `/`、无末尾 `/` 的解码路径。"""
    text = str(path or '').strip()
    if text.startswith('^/'):
        text = text[1:]
    elif text == '^':
        return '/'
    text = unquote(text).replace('\\', '/')
    if not text.startswith('/'):
        text = '/' + text
    stripped = text.rstrip('/')
    return stripped or '/'


def format_peg_target(target: str, peg_revision: int | str | None = None) -> str:
    """按 SVN peg 语法构造目标参数（含 `@` 字符或显式 peg 版本时补齐 `@...`）。"""
    text = str(target or '')
    if peg_revision is not None and str(peg_revision).strip() != '':
        return f'{text}@{str(peg_revision).strip()}'
    if '@' in text:
        return f'{text}@'
    return text


def _extract_subcommand(arguments: list[str] | tuple[str, ...]) -> str:
    for arg in arguments:
        token = str(arg or '').strip()
        if not token:
            continue
        if token == '--version':
            return token
        if token.startswith('-'):
            continue
        return token.lower()
    return ''


def run_readonly_svn(
    arguments: list[str] | tuple[str, ...],
    *,
    cwd: str | None = None,
    timeout: int = 120,
    check: bool = True,
    cancel_token: SvnCancelToken | None = None,
) -> SvnCommandResult:
    """执行白名单内的只读 SVN 命令，严格分离 stdout/stderr 原始字节流。"""
    arg_list = [str(item) for item in arguments]
    subcommand = _extract_subcommand(arg_list)
    if subcommand not in _READONLY_SUBCOMMANDS:
        raise CodeMergeSvnError(
            f'合并只读通道拒绝执行非只读 SVN 命令：{subcommand or "（空命令）"}',
            command=tuple(redact_sensitive_text(a) for a in arg_list),
        )
    if cancel_token is not None and cancel_token.cancelled:
        raise CodeMergeSvnError(
            f'SVN `{subcommand}` 已取消。',
            command=tuple(redact_sensitive_text(a) for a in arg_list),
        )
    binary = svn_binary()
    if subcommand == '--version':
        full_cmd = [binary, *arg_list]
    else:
        full_cmd = [binary, '--non-interactive', *arg_list]
    safe_cmd = tuple(redact_sensitive_text(a) for a in full_cmd)
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            full_cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        if cancel_token is not None:
            cancel_token.register_process(proc)
        stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout)
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        if proc is not None:
            SvnCancelToken._terminate_proc(proc)
        raise CodeMergeSvnError(
            f'SVN 只读命令执行超时（{timeout} 秒）：{subcommand}',
            command=safe_cmd,
        ) from exc
    except OSError as exc:
        raise CodeMergeSvnError(
            f'无法启动 SVN 命令：{exc}',
            command=safe_cmd,
        ) from exc
    finally:
        if proc is not None and cancel_token is not None:
            cancel_token.unregister_process(proc)

    if cancel_token is not None and cancel_token.cancelled:
        raise CodeMergeSvnError(
            f'SVN `{subcommand}` 已取消。',
            returncode=returncode,
            command=safe_cmd,
        )

    stdout_bytes = stdout_bytes or b''
    stderr_bytes = stderr_bytes or b''
    stderr_text = redact_sensitive_text(decode_diagnostic_bytes(stderr_bytes).strip())
    stdout_text = decode_diagnostic_bytes(stdout_bytes)
    result = SvnCommandResult(
        command=safe_cmd,
        returncode=returncode,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
        stdout_text=stdout_text,
        stderr_text=stderr_text,
    )
    if check and returncode != 0:
        detail = stderr_text or redact_sensitive_text(stdout_text.strip()) or f'退出码 {returncode}'
        raise CodeMergeSvnError(
            f'SVN `{subcommand}` 失败：{detail}',
            returncode=returncode,
            command=safe_cmd,
            stderr_text=stderr_text,
            stdout_text=stdout_text,
        )
    return result


def get_client_info(timeout: int = 30) -> SvnClientInfo:
    """读取本机 SVN 客户端路径与精确版本号。"""
    binary = svn_binary()
    result = run_readonly_svn(['--version', '--quiet'], timeout=timeout)
    version = result.stdout_text.strip().splitlines()[0].strip() if result.stdout_text.strip() else ''
    parts: list[int] = []
    for token in re.findall(r'\d+', version):
        parts.append(int(token))
        if len(parts) >= 3:
            break
    return SvnClientInfo(
        binary_path=binary,
        version=version or 'unknown',
        version_tuple=tuple(parts),
    )


def _prepare_target(target: str, *, is_url: bool | None = None) -> tuple[str, bool]:
    text = str(target or '').strip()
    if is_url is None:
        detected = bool(re.match(r'^(svn\+ssh|svn|https|http|file)://', text, re.I))
    else:
        detected = bool(is_url)
    if detected:
        return encode_svn_url_for_cli(validate_svn_url(text)), True
    return os.path.abspath(text), False


def _parse_int(value: str | None, default: int | None = None) -> int | None:
    text = str(value or '').strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        return default


def get_info(
    target: str,
    *,
    peg_revision: int | str | None = None,
    revision: int | str | None = None,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
) -> SvnTargetInfo:
    """只读读取远程 URL 或本地工作副本的 `svn info --xml`。"""
    prepared, is_url = _prepare_target(target)
    args = ['info', '--xml']
    if revision is not None and str(revision).strip() != '':
        args.extend(['-r', str(revision).strip()])
    args.append(format_peg_target(prepared, peg_revision=peg_revision))
    result = run_readonly_svn(args, timeout=timeout, cancel_token=cancel_token)
    try:
        root = ET.fromstring(result.stdout_bytes)
        entry = root.find('entry')
        if entry is None:
            raise CodeMergeSvnError(f'SVN info 未返回条目：{target}')
        repo = entry.find('repository')
        commit = entry.find('commit')
        wc_info = entry.find('wc-info')
        url_val = (entry.findtext('url') or '').strip()
        rel_url = (entry.findtext('relative-url') or '').strip()
        repo_root = (repo.findtext('root') or '').strip() if repo is not None else ''
        repo_uuid = (repo.findtext('uuid') or '').strip() if repo is not None else ''
        rev = _parse_int(entry.get('revision'), 0) or 0
        last_rev = _parse_int(commit.get('revision'), 0) if commit is not None else 0
        last_author = (commit.findtext('author') or '').strip() if commit is not None else ''
        last_date = (commit.findtext('date') or '').strip() if commit is not None else ''
        kind = (entry.get('kind') or '').strip()
        wc_root = (wc_info.findtext('wcroot-abspath') or '').strip() if wc_info is not None else ''
        wc_depth = (wc_info.findtext('depth') or '').strip() if wc_info is not None else ''
        wc_schedule = (wc_info.findtext('schedule') or '').strip() if wc_info is not None else ''
        return SvnTargetInfo(
            url=url_val,
            relative_url=rel_url,
            repo_root=repo_root,
            repo_uuid=repo_uuid,
            revision=rev,
            last_changed_rev=last_rev or 0,
            last_changed_author=last_author,
            last_changed_date=last_date,
            kind=kind,
            wc_root=os.path.abspath(wc_root) if wc_root else '',
            wc_depth=wc_depth,
            wc_schedule=wc_schedule,
            is_working_copy=(not is_url) or bool(wc_info is not None),
        )
    except ET.ParseError as exc:
        raise CodeMergeSvnError(f'无法解析 `svn info --xml` 输出：{target}') from exc


def _parse_bool_attr(value: str | None) -> bool | None:
    text = str(value or '').strip().lower()
    if text == 'true':
        return True
    if text == 'false':
        return False
    return None


def _parse_log_xml(
    xml_bytes: bytes,
    *,
    source_url: str = '',
    repo_uuid: str = '',
    repo_root: str = '',
) -> list[SvnLogEntry]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise CodeMergeSvnError('无法解析 `svn log --xml` 输出。') from exc

    entries: list[SvnLogEntry] = []
    for node in root.findall('logentry'):
        rev = _parse_int(node.get('revision'))
        if rev is None or rev <= 0:
            continue
        author = (node.findtext('author') or '').strip()
        date = (node.findtext('date') or '').strip()
        msg = node.findtext('msg') or ''
        changed: list[SvnChangedPath] = []
        paths_node = node.find('paths')
        if paths_node is not None:
            for p_node in paths_node.findall('path'):
                p_text = (p_node.text or '').strip()
                if not p_text:
                    continue
                changed.append(SvnChangedPath(
                    action=(p_node.get('action') or '').strip().upper(),
                    path=p_text,
                    kind=(p_node.get('kind') or '').strip(),
                    copyfrom_path=(p_node.get('copyfrom-path') or '').strip(),
                    copyfrom_rev=_parse_int(p_node.get('copyfrom-rev')),
                    text_mods=_parse_bool_attr(p_node.get('text-mods')),
                    prop_mods=_parse_bool_attr(p_node.get('prop-mods')),
                ))
        entries.append(SvnLogEntry(
            revision=rev,
            author=author,
            date=date,
            message=msg,
            changed_paths=tuple(changed),
            source_url=source_url,
            repo_uuid=repo_uuid,
            repo_root=repo_root,
        ))
    return entries


def get_log(
    source_url: str,
    *,
    limit: int = 100,
    start_revision: int | None = None,
    end_revision: int | None = None,
    stop_on_copy: bool = True,
    peg_revision: int | str | None = None,
    timeout: int = 90,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[SvnTargetInfo, list[SvnLogEntry]]:
    """只读加载源分支信息与提交日志（不依赖本地检出）。"""
    clean_url = validate_svn_url(source_url)
    info = get_info(clean_url, peg_revision=peg_revision, timeout=min(timeout, 60), cancel_token=cancel_token)
    cli_url = encode_svn_url_for_cli(clean_url)
    args = ['log', '--xml', '-v']
    if stop_on_copy:
        args.append('--stop-on-copy')
    if limit and int(limit) > 0:
        args.extend(['--limit', str(int(limit))])
    if start_revision is not None:
        end_rev = int(end_revision) if end_revision is not None else 1
        args.extend(['-r', f'{int(start_revision)}:{end_rev}'])
    elif end_revision is not None:
        args.extend(['-r', f'HEAD:{int(end_revision)}'])
    effective_peg = peg_revision if peg_revision is not None else info.revision
    args.append(format_peg_target(cli_url, peg_revision=effective_peg))
    result = run_readonly_svn(args, timeout=timeout, cancel_token=cancel_token)
    entries = _parse_log_xml(
        result.stdout_bytes,
        source_url=info.url or clean_url,
        repo_uuid=info.repo_uuid,
        repo_root=info.repo_root,
    )
    return info, entries


def get_revision_log_entry(
    source_url: str,
    revision: int,
    *,
    stop_on_copy: bool = True,
    peg_revision: int | str | None = None,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
) -> SvnLogEntry | None:
    """校验单个修订号是否属于指定源分支的历史；不属于则返回 None。"""
    rev = int(revision)
    if rev <= 0:
        return None
    clean_url = validate_svn_url(source_url)
    cli_url = encode_svn_url_for_cli(clean_url)
    args = ['log', '--xml', '-v', '-r', str(rev)]
    if stop_on_copy:
        args.append('--stop-on-copy')
    args.append(format_peg_target(cli_url, peg_revision=peg_revision))
    result = run_readonly_svn(args, timeout=timeout, check=False, cancel_token=cancel_token)
    if result.returncode != 0:
        err = result.stderr_text
        # 明确的不存在或不在该分支路径历史中的 SVN 错误码，转为“非本分支有效版本”
        if any(code in err for code in ('E160006', 'E195012', 'E160013')):
            return None
        raise CodeMergeSvnError(
            f'核验源分支修订号 r{rev} 失败：{err or f"退出码 {result.returncode}"}',
            returncode=result.returncode,
            command=result.command,
            stderr_text=err,
            stdout_text=result.stdout_text,
        )
    entries = _parse_log_xml(result.stdout_bytes, source_url=clean_url)
    for entry in entries:
        if entry.revision == rev:
            return entry
    return None


def get_branch_ancestry_lineage(
    branch_url: str,
    *,
    repo_root: str,
    peg_revision: int | str | None = None,
    max_hops: int = 12,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
) -> SvnBranchLineage:
    """沿 SVN copy-from 历史严格向上追溯连续节点历史段 `(path, origin_rev, end_rev)`。

    关键约束：
    - 同一路径在不同历史时期若经历删除后同址重建，`origin_rev` 不同，绝不会误判为同一祖先节点；
    - 历史查询失败、权限不足导致日志或路径为空时，直接抛出 `CodeMergeSvnError`（fail-closed）；
    - 超出跳数上限时标记 `complete=False`，调用方仅能采信已验证的连续节点段。
    """
    clean_root = validate_svn_url(repo_root).rstrip('/')
    info = get_info(branch_url, peg_revision=peg_revision, timeout=timeout, cancel_token=cancel_token)
    current_rel = normalize_repo_rel_path(info.relative_url)
    current_peg = int(peg_revision) if isinstance(peg_revision, int) else (
        int(str(peg_revision)) if peg_revision is not None and str(peg_revision).isdigit() else info.revision
    )
    visited: set[tuple[str, int]] = set()
    segments: list[SvnLineageSegment] = []
    complete = True
    hop_limit = max(1, int(max_hops))

    for hop in range(hop_limit):
        key = (current_rel, current_peg)
        if key in visited:
            break
        visited.add(key)

        cur_url = f'{clean_root}{current_rel}' if current_rel != '/' else clean_root
        cli_url = encode_svn_url_for_cli(cur_url)
        # 升序取 --stop-on-copy 第一条提交，得到该节点当前生命周期的精确创建修订号 origin_rev
        result = run_readonly_svn(
            [
                'log', '--xml', '-v', '--stop-on-copy',
                '--limit', '1', '-r', f'1:{current_peg}',
                format_peg_target(cli_url, peg_revision=current_peg),
            ],
            timeout=timeout,
            check=True,
            cancel_token=cancel_token,
        )
        entries = _parse_log_xml(result.stdout_bytes, source_url=cur_url)
        if not entries:
            raise CodeMergeSvnError(
                f'无法读取路径 `{current_rel}@r{current_peg}` 的节点创建历史（可能权限不足或历史不可见）。'
            )
        origin_entry = entries[0]
        if not origin_entry.changed_paths:
            raise CodeMergeSvnError(
                f'路径 `{current_rel}@r{current_peg}` 的创建记录 r{origin_entry.revision} 缺少变更路径证据，无法核实谱系。'
            )

        next_rel = ''
        next_rev: int | None = None
        for changed in origin_entry.changed_paths:
            if not changed.copyfrom_path or changed.copyfrom_rev is None:
                continue
            changed_norm = normalize_repo_rel_path(changed.path)
            if changed_norm == current_rel:
                next_rel = normalize_repo_rel_path(changed.copyfrom_path)
                next_rev = changed.copyfrom_rev
                break
            if current_rel.startswith(changed_norm + '/'):
                suffix = current_rel[len(changed_norm):]
                next_rel = normalize_repo_rel_path(changed.copyfrom_path.rstrip('/') + suffix)
                next_rev = changed.copyfrom_rev
                break

        segments.append(SvnLineageSegment(
            path=current_rel,
            origin_rev=origin_entry.revision,
            end_rev=current_peg,
            copyfrom_path=next_rel,
            copyfrom_rev=next_rev,
        ))

        if not next_rel or next_rev is None or next_rel == '/':
            break
        if hop == hop_limit - 1:
            complete = False
            break
        current_rel = next_rel
        current_peg = next_rev

    return SvnBranchLineage(segments=tuple(segments), complete=complete)


def find_common_lineage_ancestors(
    source_lineage: SvnBranchLineage,
    target_lineage: SvnBranchLineage,
) -> tuple[SvnLineageSegment, ...]:
    """基于 `(path, origin_rev)` 核验两条谱系是否共享同一段连续 SVN 节点历史。"""
    target_index: dict[tuple[str, int], SvnLineageSegment] = {}
    for seg in target_lineage.segments:
        if seg.path != '/' and seg.origin_rev > 0 and seg.end_rev >= seg.origin_rev:
            target_index[(seg.path, seg.origin_rev)] = seg

    common: list[SvnLineageSegment] = []
    for seg in source_lineage.segments:
        if seg.path == '/' or seg.origin_rev <= 0 or seg.end_rev < seg.origin_rev:
            continue
        if (seg.path, seg.origin_rev) in target_index:
            common.append(seg)
    return tuple(common)


def get_branch_ancestry_paths(
    branch_url: str,
    *,
    repo_root: str,
    peg_revision: int | str | None = None,
    max_hops: int = 12,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[str, ...]:
    """兼容辅助函数：返回分支谱系路径列表（核验共同祖先请使用 get_branch_ancestry_lineage）。"""
    lineage = get_branch_ancestry_lineage(
        branch_url,
        repo_root=repo_root,
        peg_revision=peg_revision,
        max_hops=max_hops,
        timeout=timeout,
        cancel_token=cancel_token,
    )
    return tuple(seg.path for seg in lineage.segments)


def get_revision_diff_bytes(
    source_url: str,
    revision: int,
    *,
    peg_revision: int | str | None = None,
    timeout: int = 90,
    cancel_token: SvnCancelToken | None = None,
) -> bytes:
    """只读读取单次提交的原始统一差异字节流（不做 strip/重编码）。"""
    rev = int(revision)
    if rev <= 0:
        raise ValueError(f'无效修订号：{revision}')
    clean_url = validate_svn_url(source_url)
    cli_url = encode_svn_url_for_cli(clean_url)
    effective_peg = peg_revision if peg_revision is not None else rev
    args = ['diff', '-c', str(rev), format_peg_target(cli_url, peg_revision=effective_peg)]
    result = run_readonly_svn(args, timeout=timeout, cancel_token=cancel_token)
    return result.stdout_bytes


def cat_file_bytes(
    target: str,
    *,
    revision: int | str | None = None,
    peg_revision: int | str | None = None,
    timeout: int = 90,
    cancel_token: SvnCancelToken | None = None,
) -> bytes:
    """逐字节读取 SVN 文件原文（严格保留 BOM、CRLF/LF 与末尾空白）。"""
    prepared, _is_url = _prepare_target(target)
    args = ['cat']
    if revision is not None and str(revision).strip() != '':
        args.extend(['-r', str(revision).strip()])
    args.append(format_peg_target(prepared, peg_revision=peg_revision))
    result = run_readonly_svn(args, timeout=timeout, cancel_token=cancel_token)
    return result.stdout_bytes


def get_property_bytes(
    target: str,
    prop_name: str,
    *,
    revision: int | str | None = None,
    peg_revision: int | str | None = None,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
) -> bytes | None:
    """使用 `svn propget --strict` 精确读取单个属性原始字节；属性不存在时返回 None。"""
    name = str(prop_name or '').strip()
    if not name:
        raise ValueError('属性名不能为空')
    prepared, _is_url = _prepare_target(target)
    args = ['propget', '--strict', name]
    if revision is not None and str(revision).strip() != '':
        args.extend(['-r', str(revision).strip()])
    args.append(format_peg_target(prepared, peg_revision=peg_revision))
    result = run_readonly_svn(args, timeout=timeout, check=False, cancel_token=cancel_token)
    if result.returncode != 0:
        err = result.stderr_text
        if 'W200017' in err or 'Property' in err and 'not found' in err:
            return None
        raise CodeMergeSvnError(
            f'读取属性 {name} 失败：{err or f"退出码 {result.returncode}"}',
            returncode=result.returncode,
            command=result.command,
            stderr_text=err,
            stdout_text=result.stdout_text,
        )
    if not result.stdout_bytes and not result.stderr_bytes:
        # 需区分“属性存在但为空”与“属性不存在”：用 proplist 核实一次
        props = get_properties(
            target,
            revision=revision,
            peg_revision=peg_revision,
            timeout=timeout,
            cancel_token=cancel_token,
        )
        if not any(prop.name == name for prop in props):
            return None
    return result.stdout_bytes


def get_properties(
    target: str,
    *,
    revision: int | str | None = None,
    peg_revision: int | str | None = None,
    recursive: bool = False,
    timeout: int = 60,
    cancel_token: SvnCancelToken | None = None,
) -> list[SvnPropertyValue]:
    """只读读取目标的全部 SVN 属性（含目录属性与 svn:mergeinfo）。"""
    prepared, _is_url = _prepare_target(target)
    args = ['proplist', '--xml', '-v']
    if recursive:
        args.append('-R')
    if revision is not None and str(revision).strip() != '':
        args.extend(['-r', str(revision).strip()])
    args.append(format_peg_target(prepared, peg_revision=peg_revision))
    result = run_readonly_svn(args, timeout=timeout, cancel_token=cancel_token)
    try:
        root = ET.fromstring(result.stdout_bytes)
    except ET.ParseError as exc:
        raise CodeMergeSvnError(f'无法解析 `svn proplist --xml` 输出：{target}') from exc

    values: list[SvnPropertyValue] = []
    for target_node in root.findall('target'):
        t_path = target_node.get('path') or ''
        for prop_node in target_node.findall('property'):
            p_name = (prop_node.get('name') or '').strip()
            if not p_name:
                continue
            p_text = prop_node.text or ''
            p_bytes = p_text.encode('utf-8')
            values.append(SvnPropertyValue(
                path=t_path,
                name=p_name,
                value_bytes=p_bytes,
                value_text=p_text,
            ))
    return values


def _rel_wc_path(wc_root: str, entry_path: str) -> tuple[str, str]:
    abs_path = entry_path if os.path.isabs(entry_path) else os.path.abspath(os.path.join(wc_root, entry_path))
    try:
        rel = os.path.relpath(abs_path, wc_root)
    except ValueError:
        rel = entry_path
    if rel in ('.', ''):
        return '', abs_path
    return rel.replace('\\', '/'), abs_path


def _parse_status_xml(wc_root: str, xml_bytes: bytes) -> tuple[list[SvnStatusEntry], int | None]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise CodeMergeSvnError(f'无法解析 `svn status --xml` 输出：{wc_root}') from exc

    target_rev: int | None = None
    against = root.find('.//against')
    if against is not None:
        target_rev = _parse_int(against.get('revision'))

    entries: list[SvnStatusEntry] = []
    root_abs = os.path.abspath(wc_root)
    for entry_node in root.findall('.//entry'):
        raw_path = entry_node.get('path')
        if raw_path is None:
            continue
        rel_path, abs_path = _rel_wc_path(root_abs, raw_path)
        wc_node = entry_node.find('wc-status')
        repos_node = entry_node.find('repos-status')
        wc_item = 'none'
        wc_props = 'none'
        wc_rev: int | None = None
        wc_switched = False
        wc_tree_conflicted = False
        wc_copied = False
        moved_from = ''
        moved_to = ''
        if wc_node is not None:
            wc_item = (wc_node.get('item') or 'normal').strip() or 'normal'
            wc_props = (wc_node.get('props') or 'none').strip() or 'none'
            wc_rev = _parse_int(wc_node.get('revision'))
            wc_switched = (wc_node.get('switched') or '').strip().lower() == 'true'
            wc_tree_conflicted = (wc_node.get('tree-conflicted') or '').strip().lower() == 'true'
            wc_copied = (wc_node.get('copied') or '').strip().lower() == 'true'
            raw_mf = (wc_node.get('moved-from') or '').strip()
            raw_mt = (wc_node.get('moved-to') or '').strip()
            if raw_mf:
                moved_from, _ = _rel_wc_path(root_abs, raw_mf)
            if raw_mt:
                moved_to, _ = _rel_wc_path(root_abs, raw_mt)
        repos_item = 'none'
        repos_props = 'none'
        repos_rev: int | None = None
        if repos_node is not None:
            repos_item = (repos_node.get('item') or 'none').strip() or 'none'
            repos_props = (repos_node.get('props') or 'none').strip() or 'none'
            repos_rev = _parse_int(repos_node.get('revision'))
        entries.append(SvnStatusEntry(
            path=rel_path,
            abs_path=abs_path,
            wc_item=wc_item,
            wc_props=wc_props,
            wc_revision=wc_rev,
            wc_switched=wc_switched,
            wc_tree_conflicted=wc_tree_conflicted,
            wc_copied=wc_copied,
            moved_from=moved_from,
            moved_to=moved_to,
            repos_item=repos_item,
            repos_props=repos_props,
            repos_rev=repos_rev,
        ))
    return entries, target_rev


def _scan_wc_sparse_and_excluded(
    abs_wc: str,
    *,
    timeout: int = 120,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[str, ...]:
    """递归执行本地 `svn info --xml -R` 检查稀疏子目录与排除项（纯本地 wc.db 读取）。"""
    res = run_readonly_svn(['info', '--xml', '-R', abs_wc], timeout=timeout, cancel_token=cancel_token)
    try:
        root = ET.fromstring(res.stdout_bytes)
    except ET.ParseError as exc:
        raise CodeMergeSvnError(f'无法解析递归 `svn info --xml -R` 输出：{abs_wc}') from exc

    problems: list[str] = []
    for entry_node in root.findall('entry'):
        raw_path = entry_node.get('path') or ''
        kind = (entry_node.get('kind') or '').strip().lower()
        wc_info = entry_node.find('wc-info')
        depth = (wc_info.findtext('depth') or '').strip().lower() if wc_info is not None else ''
        rel_path, _abs_path = _rel_wc_path(abs_wc, raw_path)
        label = rel_path or '<工作副本根目录>'
        if depth == 'exclude':
            problems.append(f'{label}(exclude)')
        elif kind == 'dir' and depth and depth != 'infinity':
            problems.append(f'{label}({depth})')
        elif depth in ('empty', 'files', 'immediates', 'unknown'):
            problems.append(f'{label}({depth})')
    return tuple(problems)


def get_working_copy_snapshot(
    wc_path: str,
    *,
    check_remote: bool = True,
    timeout: int = 120,
    cancel_token: SvnCancelToken | None = None,
) -> SvnWorkingCopySnapshot:
    """只读检查目标工作副本完整性（含递归稀疏/排除项）、本地脏状态与目标路径远端差异。

    当 check_remote=True 且远端检查失败时，不静默判为已同步，而是明确记录 remote_check_error。
    """
    abs_wc = os.path.abspath(str(wc_path or '').strip())
    if not wc_path or not os.path.isdir(abs_wc):
        raise CodeMergeSvnError(f'目标工作副本目录不存在：{wc_path or "（空）"}')

    info = get_info(abs_wc, timeout=min(timeout, 60), cancel_token=cancel_token)
    is_wc_root = True
    if info.wc_root:
        is_wc_root = os.path.normcase(os.path.abspath(info.wc_root)) == os.path.normcase(abs_wc)

    # 递归核查所有子目录与文件的检出深度/排除项，防止根目录 infinity 但子目录稀疏或 exclude 漏检
    sparse_entries = _scan_wc_sparse_and_excluded(abs_wc, timeout=timeout, cancel_token=cancel_token)

    remote_check_performed = False
    remote_check_error = ''
    target_rev: int | None = None
    entries: list[SvnStatusEntry] = []

    if check_remote:
        remote_res = run_readonly_svn(
            ['status', '--xml', '-u', '-v', abs_wc],
            timeout=timeout,
            check=False,
            cancel_token=cancel_token,
        )
        if remote_res.returncode == 0:
            entries, target_rev = _parse_status_xml(abs_wc, remote_res.stdout_bytes)
            remote_check_performed = True
        else:
            remote_check_error = (
                remote_res.stderr_text
                or remote_res.stdout_text.strip()
                or f'远端状态查询失败（退出码 {remote_res.returncode}）'
            )
            local_res = run_readonly_svn(
                ['status', '--xml', '-v', abs_wc],
                timeout=timeout,
                check=True,
                cancel_token=cancel_token,
            )
            entries, target_rev = _parse_status_xml(abs_wc, local_res.stdout_bytes)
    else:
        local_res = run_readonly_svn(
            ['status', '--xml', '-v', abs_wc],
            timeout=timeout,
            check=True,
            cancel_token=cancel_token,
        )
        entries, target_rev = _parse_status_xml(abs_wc, local_res.stdout_bytes)

    has_local_changes = False
    has_conflicts = False
    has_unversioned = False
    has_switched = False
    has_externals = False
    has_incomplete = bool(sparse_entries) or bool(info.wc_depth and info.wc_depth != 'infinity')
    distinct_revs: set[int] = set()
    remote_changes: list[SvnStatusEntry] = []

    for entry in entries:
        if entry.has_conflict:
            has_conflicts = True
        if entry.wc_item in _LOCAL_DIRTY_ITEMS or entry.wc_props in ('modified', 'conflicted'):
            has_local_changes = True
        if entry.wc_item == 'unversioned':
            has_unversioned = True
        if entry.wc_switched:
            has_switched = True
        if entry.wc_item == 'external':
            has_externals = True
        if entry.wc_item == 'incomplete':
            has_incomplete = True
        if (
            entry.wc_revision is not None
            and entry.wc_item not in ('unversioned', 'ignored', 'external', 'added', 'none')
        ):
            distinct_revs.add(entry.wc_revision)
        if entry.has_remote_change:
            remote_changes.append(entry)

    sorted_revs = tuple(sorted(distinct_revs))
    has_mixed_revisions = len(sorted_revs) > 1
    remote_behind = bool(remote_check_performed and remote_changes)

    return SvnWorkingCopySnapshot(
        wc_path=abs_wc,
        info=info,
        entries=tuple(entries),
        target_revision=target_rev,
        is_wc_root=is_wc_root,
        has_local_changes=has_local_changes,
        has_conflicts=has_conflicts,
        has_unversioned=has_unversioned,
        has_switched=has_switched,
        has_externals=has_externals,
        has_incomplete=has_incomplete,
        sparse_entries=sparse_entries,
        has_mixed_revisions=has_mixed_revisions,
        distinct_revisions=sorted_revs,
        remote_behind=remote_behind,
        remote_changes=tuple(remote_changes),
        remote_check_performed=remote_check_performed,
        remote_check_error=remote_check_error,
    )


def get_single_path_status_entry(
    wc_root: str,
    target_abs: str,
    *,
    timeout: int = 30,
    cancel_token: SvnCancelToken | None = None,
) -> SvnStatusEntry | None:
    """只读查询工作副本中单个路径的非递归 `svn status --xml -v --depth empty` 状态（避免全仓扫描）。"""
    abs_root = os.path.abspath(wc_root)
    rel_target, norm_abs = _rel_wc_path(abs_root, target_abs)
    res = run_readonly_svn(
        ['status', '--xml', '-v', '--depth', 'empty', format_peg_target(norm_abs)],
        timeout=timeout,
        check=False,
        cancel_token=cancel_token,
    )
    if res.returncode != 0:
        err = res.stderr_text
        if 'W155010' in err or 'W155007' in err or 'not found' in err.lower():
            return None
        raise CodeMergeSvnError(
            f'单路径 SVN 状态查询失败（{rel_target or "<root>"}）：{err or f"退出码 {res.returncode}"}',
            returncode=res.returncode,
            command=res.command,
            stderr_text=err,
            stdout_text=res.stdout_text,
        )
    entries, _ = _parse_status_xml(abs_root, res.stdout_bytes)
    for entry in entries:
        if entry.path == rel_target:
            return entry
    return None


def get_path_conflict_aux_files(
    wc_root: str,
    target_abs: str,
    *,
    wc_item: str = 'normal',
    wc_props: str = 'none',
    is_dir: bool = False,
    timeout: int = 30,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[str, ...]:
    """基于真实 `svn info --xml <target@>` 冲突元数据提取关联冲突辅助文件路径（严禁按文件名后缀猜测，失败一律 fail-closed）。"""
    abs_root = os.path.abspath(wc_root)
    rel_target, norm_abs = _rel_wc_path(abs_root, target_abs)
    res = run_readonly_svn(
        ['info', '--xml', format_peg_target(norm_abs)],
        timeout=timeout,
        check=False,
        cancel_token=cancel_token,
    )
    if res.returncode != 0 or not res.stdout_bytes:
        err = res.stderr_text or res.stdout_text.strip() or f'退出码 {res.returncode}'
        raise CodeMergeSvnError(
            f'查询冲突元数据 `svn info --xml` 失败（{rel_target or "<root>"}）：{err}',
            returncode=res.returncode,
            command=res.command,
            stderr_text=err,
            stdout_text=res.stdout_text,
        )
    try:
        root = ET.fromstring(res.stdout_bytes)
    except ET.ParseError as exc:
        raise CodeMergeSvnError(f'无法解析单路径 `svn info --xml` 冲突元数据：{rel_target or "<root>"}') from exc

    found: set[str] = set()
    saw_text_conflict_meta = False
    saw_prop_conflict_meta = False
    for conflict_node in root.findall('.//conflict'):
        for tag in ('prev-base-file', 'prev-wc-file', 'cur-base-file'):
            txt = (conflict_node.findtext(tag) or '').strip()
            if not txt:
                continue
            saw_text_conflict_meta = True
            rel_aux, abs_aux = _rel_wc_path(abs_root, txt)
            if not rel_aux or rel_aux.startswith('..'):
                raise CodeMergeSvnError(f'冲突元数据指向工作副本外部路径：{txt}')
            if os.path.isfile(abs_aux):
                found.add(rel_aux)
        for tag in ('prop-file', 'prop-reject-file'):
            txt = (conflict_node.findtext(tag) or '').strip()
            if not txt:
                continue
            saw_prop_conflict_meta = True
            rel_aux, abs_aux = _rel_wc_path(abs_root, txt)
            if not rel_aux or rel_aux.startswith('..'):
                raise CodeMergeSvnError(f'属性冲突元数据指向工作副本外部路径：{txt}')
            if os.path.isfile(abs_aux):
                found.add(rel_aux)

    if wc_item == 'conflicted' and not saw_text_conflict_meta:
        raise CodeMergeSvnError(
            f'SVN 报告正文冲突但 `svn info --xml` 缺少文本冲突辅助文件元数据（{rel_target or "<root>"}），按安全原则拒绝自动判定。'
        )
    if wc_props == 'conflicted' and not saw_prop_conflict_meta:
        raise CodeMergeSvnError(
            f'SVN 报告属性冲突但 `svn info --xml` 缺少属性冲突材料元数据（{rel_target or "<root>"}），按安全原则拒绝自动判定。'
        )

    return tuple(sorted(found))
