# -*- coding: utf-8 -*-
import calendar
import datetime
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlparse, urlsplit, urlunsplit


class SvnError(RuntimeError):
    pass


def svn_binary():
    path = shutil.which('svn')
    if not path:
        raise SvnError('未找到 SVN 命令行。请先安装 TortoiseSVN 并勾选 command line client tools。')
    return path


def _decode_output(data):
    for encoding in ('utf-8', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace')


def run_svn(arguments, cwd=None, check=True, timeout=300):
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    result = subprocess.run(
        [svn_binary(), '--non-interactive', *arguments],
        cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=flags, timeout=timeout,
    )
    output = _decode_output(result.stdout).strip()
    if check and result.returncode:
        raise SvnError(output or f'SVN 命令失败，退出码 {result.returncode}')
    return {'returncode': result.returncode, 'output': output}


def normalize_svn_url(url):
    """清洗从记事本/资源管理器粘贴的地址：BOM、全角冒号、反斜杠、首尾空白。

    路径段内的空格必须保留（需求文档目录常含空格，如「REQ-xxxx-SP 北分…」）。
    只去掉换行/制表，以及「://」「/」两侧因粘贴产生的空白。
    """
    value = str(url or '').replace('\ufeff', '').replace('\u200b', '').strip()
    value = value.translate(str.maketrans({
        '：': ':', '／': '/', '＼': '\\',
        '＂': '"', '＇': "'",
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
        # file:///C:/... 必须保留第三斜杠，否则 Windows 盘符会被 svn 解析成 host
        prefix = ':///' if scheme == 'file' else '://'
        value = f'{scheme}{prefix}{rest}'
    return value.rstrip('/')


def encode_svn_url_for_cli(url):
    """IRI → URI：空格、中文、【】等编码后再交给 svn 命令行，已编码的 %XX 不二次编码。"""
    parsed = urlsplit(str(url or ''))
    path = quote(unquote(parsed.path), safe='/%:')
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def validate_svn_url(url):
    raw = str(url or '').strip()
    value = normalize_svn_url(raw)
    parsed = urlparse(value)
    scheme = (parsed.scheme or '').lower()
    if scheme not in ('http', 'https', 'svn', 'svn+ssh', 'file') or not (parsed.netloc or parsed.path):
        shown = raw[:80] or '（空）'
        raise ValueError(
            'SVN 地址请写成 svn://服务器/路径\n'
            '例如：svn://192.0.2.10:13690/项目名/int\n'
            f'当前填的是：{shown}'
        )
    return value


def _remote_svn_url(url):
    return encode_svn_url_for_cli(validate_svn_url(url))


def join_svn_url(*parts):
    chunks = [str(parts[0] or '').rstrip('/')]
    for part in parts[1:]:
        text = str(part or '').strip().strip('/')
        if text:
            chunks.append(text)
    return '/'.join(chunks)


def svn_list(url, recursive=False):
    """列出远程目录条目名。目录名不带末尾 /。"""
    clean = _remote_svn_url(url)
    args = ['list', clean]
    if recursive:
        args.insert(1, '--recursive')
    result = run_svn(args)
    names = []
    for line in result['output'].splitlines():
        text = line.strip().rstrip('/')
        if text:
            names.append(text)
    return names


def svn_export(url, target_path):
    clean = _remote_svn_url(url)
    target = os.path.abspath(target_path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    result = run_svn(['export', '--force', clean, target], timeout=300)
    return {'path': target, 'output': result['output']}


def svn_mkdir_remote(url, message='create directory'):
    clean = _remote_svn_url(url)
    return run_svn(['mkdir', '--parents', clean, '-m', str(message or 'create directory')])


def svn_import(local_path, url, message):
    target = os.path.abspath(local_path)
    if not os.path.isdir(target):
        raise ValueError(f'本地目录不存在：{target}')
    clean = _remote_svn_url(url)
    result = run_svn(['import', target, clean, '-m', str(message or 'import')], timeout=300)
    return {'url': clean, 'output': result['output']}


def working_copy_info(path):
    target = os.path.abspath(path)
    result = run_svn(['info', '--xml', target])
    try:
        entry = ET.fromstring(result['output']).find('entry')
        repository = entry.find('repository')
        commit = entry.find('commit')
        return {
            'local_path': target,
            'svn_url': entry.findtext('url', ''),
            'svn_root': repository.findtext('root', '') if repository is not None else '',
            'svn_uuid': repository.findtext('uuid', '') if repository is not None else '',
            'svn_revision': entry.get('revision', ''),
            'last_changed_revision': commit.get('revision', '') if commit is not None else '',
        }
    except (ET.ParseError, AttributeError) as exc:
        raise SvnError(f'无法解析 SVN 工作副本信息：{target}') from exc


def svn_status(path):
    result = run_svn(['status', path], check=False)
    lines = [line.rstrip() for line in result['output'].splitlines() if line.strip()]
    return {
        'clean': result['returncode'] == 0 and not lines,
        'changes': lines,
        'text': '\n'.join(lines) if lines else '工作副本干净，无本地改动',
        'returncode': result['returncode'],
    }


SVN_DIRTY_STATUSES = frozenset({
    'modified', 'added', 'deleted', 'replaced', 'missing',
    'unversioned', 'conflicted', 'obstructed', 'incomplete',
})


def _rel_to_working_copy(root, entry_path):
    abs_path = entry_path if os.path.isabs(entry_path) else os.path.abspath(os.path.join(root, entry_path))
    try:
        rel = os.path.relpath(abs_path, root)
    except ValueError:
        rel = entry_path
    if rel in ('.', ''):
        return ''
    return rel.replace('\\', '/')


def parse_svn_status_xml(root, output):
    """解析 `svn status --xml`：返回 (locks, statuses)。

    locks: {系统分隔符相对路径: meta}
    statuses: {posix 相对路径: wc-status item}
    """
    locks, statuses = {}, {}
    text = str(output or '').strip()
    if not text:
        return locks, statuses
    try:
        tree = ET.fromstring(text)
    except ET.ParseError:
        return locks, statuses

    def _lock_meta(lock_node, scope):
        if lock_node is None:
            return None
        return {
            'owner': (lock_node.findtext('owner') or '').strip(),
            'created': (lock_node.findtext('created') or '').strip(),
            'comment': (lock_node.findtext('comment') or '').strip(),
            'token': (lock_node.findtext('token') or '').strip(),
            'scope': scope,
        }

    root_abs = os.path.abspath(root)
    for entry in tree.findall('.//entry'):
        entry_path = entry.get('path') or ''
        if not entry_path:
            continue
        rel = _rel_to_working_copy(root_abs, entry_path)
        if not rel:
            continue
        wc_status = entry.find('wc-status')
        repos_status = entry.find('repos-status')
        item = 'normal'
        if wc_status is not None:
            item = (wc_status.get('item') or 'normal').strip() or 'normal'
        statuses[rel] = item
        meta = None
        if wc_status is not None:
            meta = _lock_meta(wc_status.find('lock'), 'wc')
        if meta is None and repos_status is not None:
            meta = _lock_meta(repos_status.find('lock'), 'repos')
        if meta is None:
            continue
        locks[rel.replace('/', os.sep).replace('\\', os.sep)] = meta
    return locks, statuses


def attach_svn_status(files, statuses):
    """把 SVN 状态写进文件条目；脏子项会把父目录标成 modified。"""
    norm = {}
    for key, value in (statuses or {}).items():
        rel = str(key or '').replace('\\', '/').strip('/')
        if rel:
            norm[rel] = str(value or 'normal')
    dirty = set()
    for entry in files or []:
        rel = str(entry.get('relative_path') or '').replace('\\', '/').strip('/')
        code = norm.get(rel, 'normal')
        entry['svn_status'] = code
        if code in SVN_DIRTY_STATUSES:
            dirty.add(rel)
    for entry in files or []:
        if not entry.get('is_dir'):
            continue
        rel = str(entry.get('relative_path') or '').replace('\\', '/').strip('/')
        prefix = f'{rel}/' if rel else ''
        if any(item == rel or (prefix and item.startswith(prefix)) for item in dirty):
            if entry.get('svn_status') not in SVN_DIRTY_STATUSES:
                entry['svn_status'] = 'modified'
    return files


def working_copy_state(path, show_updates=False, timeout=180):
    """一次 `svn status --xml -v` 同时取锁与每文件状态。"""
    root = os.path.abspath(path)
    if not os.path.isdir(root):
        return {}, {}
    args = ['status', '--xml', '-v', root]
    if show_updates:
        args.insert(1, '-u')
    result = run_svn(args, check=False, timeout=timeout)
    return parse_svn_status_xml(root, result.get('output') or '')


def working_copy_locks(path, show_updates=False, timeout=180):
    """读取工作副本真实锁状态（以 SVN 为准，不是本机台账缓存）。

    - 默认不访问服务器：仅本工作副本持有的锁（status 中的 K / wc-status/lock）
    - show_updates=True 时带 -u，可看到他人持有的仓库锁（需内网）

    返回：{ 相对路径: {owner, created, comment, token, scope} }
    scope: 'wc' | 'repos'
    """
    try:
        locks, _statuses = working_copy_state(path, show_updates=show_updates, timeout=timeout)
    except SvnError:
        return {}
    return locks


def workspace_snapshot(path, *, sync_locks=True, lock_show_updates=False):
    """文件列表 + SVN 锁 + 每文件提交状态，供 UI 一次后台加载。"""
    files = workspace_files(path)
    locks, statuses = {}, {}
    if sync_locks and os.path.isdir(os.path.join(os.path.abspath(path), '.svn')):
        try:
            locks, statuses = working_copy_state(path, show_updates=lock_show_updates)
        except SvnError:
            locks, statuses = {}, {}
        except Exception:
            locks, statuses = {}, {}
    attach_svn_status(files, statuses)
    return {'files': files, 'locks': locks}


MONTH_PATTERNS = (
    re.compile(r'(?:(20\d{2})[年._/-]?)?(0?[1-9]|1[0-2])月', re.I),
    re.compile(r'(?<!\d)(20\d{2})[._/-](0?[1-9]|1[0-2])(?!\d)'),
)

CHINESE_MONTHS = {
    '一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6,
    '七': 7, '八': 8, '九': 9, '十': 10, '十一': 11, '十二': 12,
}


def infer_online_month(path, default_year=None):
    default_year = default_year or datetime.date.today().year
    parts = list(reversed(os.path.normpath(path).split(os.sep)))
    for part in parts:
        chinese = re.search(r'(?:(20\d{2})年?)?(十一|十二|十|[一二三四五六七八九])月', part)
        if chinese:
            year = int(chinese.group(1) or default_year)
            return f'{year:04d}-{CHINESE_MONTHS[chinese.group(2)]:02d}'
        for pattern in MONTH_PATTERNS:
            match = pattern.search(part)
            if match:
                year = int(match.group(1) or default_year)
                month = int(match.group(2))
                return f'{year:04d}-{month:02d}'
    return ''


def month_end_date(month_text):
    if not re.fullmatch(r'20\d{2}-(?:0[1-9]|1[0-2])', str(month_text or '')):
        return ''
    year, month = map(int, month_text.split('-'))
    return f'{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}'


def infer_record_kind(text):
    return 'BUG' if re.search(r'(?i)(?:\bBUG\b|\bDEF[-_]|缺陷|问题单)', str(text or '')) else '需求'


def folder_file_snapshot(path, ignored=None):
    ignored = ignored or set()
    file_count = 0
    latest_mtime = 0.0
    for current, directories, files in os.walk(path):
        directories[:] = [name for name in directories if name not in ignored and name != '.svn']
        for name in files:
            if name.startswith('~$'):
                continue
            try:
                latest_mtime = max(latest_mtime, os.path.getmtime(os.path.join(current, name)))
                file_count += 1
            except OSError:
                pass
    modified_at = datetime.datetime.fromtimestamp(latest_mtime).isoformat(timespec='seconds') if latest_mtime else ''
    return file_count, modified_at


def _top_level_doc_names(path):
    names = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                if entry.is_file() and not entry.name.startswith('~$'):
                    names.append(entry.name)
    except OSError:
        pass
    return sorted(names)


def scan_working_copies(root):
    base = os.path.abspath(root)
    if not os.path.isdir(base):
        raise ValueError('选择的需求根目录不存在。')
    ignored = {'.git', '__pycache__', 'node_modules', 'build', 'dist', '.svn'}
    base_name = os.path.basename(base)
    if base_name in ignored or base_name.lower() in ignored:
        return []

    root_year_match = re.search(r'(20\d{2})', base_name)
    default_year = int(root_year_match.group(1)) if root_year_match else datetime.date.today().year
    copies = []
    svn_paths = set()

    for current, directories, _files in os.walk(base):
        norm_current = os.path.normcase(os.path.abspath(current))
        if any(norm_current == sp or norm_current.startswith(sp + os.sep) for sp in svn_paths):
            directories[:] = []
            continue
        if '.svn' in directories:
            svn_paths.add(norm_current)
            directories[:] = []
            file_count, modified_at = folder_file_snapshot(current, ignored)
            relative = os.path.relpath(current, base)
            if relative in ('.', ''):
                relative = os.path.basename(current.rstrip(os.sep))
            try:
                info = working_copy_info(current)
                status = svn_status(current)
                info.update({
                    'relative_path': relative,
                    'online_month': infer_online_month(relative, default_year) or infer_online_month(current, default_year),
                    'record_kind': infer_record_kind(relative),
                    'svn_status': status['text'],
                    'changed_count': len(status['changes']),
                    'workspace_kind': 'svn',
                    'file_count': file_count,
                    'source_modified_at': modified_at,
                    'doc_names': _top_level_doc_names(current),
                })
                copies.append(info)
            except SvnError as exc:
                copies.append({
                    'local_path': current,
                    'relative_path': relative,
                    'svn_url': '',
                    'svn_revision': '',
                    'online_month': infer_online_month(relative, default_year) or infer_online_month(current, default_year),
                    'record_kind': infer_record_kind(relative),
                    'svn_status': str(exc),
                    'changed_count': 0,
                    'error': str(exc),
                    'workspace_kind': 'svn',
                    'file_count': file_count,
                    'source_modified_at': modified_at,
                    'doc_names': _top_level_doc_names(current),
                })
            continue
        directories[:] = [name for name in directories if name not in ignored]

    # 普通目录候选规则
    # 先扫描直接子项：子目录与直接非临时文件
    subdirs = []
    month_dirs = []
    has_direct_files = False
    try:
        with os.scandir(base) as it:
            for entry in it:
                if entry.name in ignored:
                    continue
                if entry.is_dir():
                    subdirs.append(entry)
                    m = infer_online_month(entry.name, default_year)
                    if m:
                        month_dirs.append((entry, m))
                elif entry.is_file() and not entry.name.startswith('~$'):
                    has_direct_files = True
    except OSError:
        pass

    folder_candidates = []
    base_month = infer_online_month(base_name, default_year)

    if month_dirs:
        # 1. 已有 root/月份/REQ 布局必须优先保留，即使 root 有 README/索引文件也不能当成单个需求
        for month_entry, month in month_dirs:
            try:
                child_dirs = [
                    e for e in os.scandir(month_entry.path)
                    if e.is_dir() and e.name not in ignored
                ]
            except OSError:
                child_dirs = []
            if not child_dirs:
                folder_candidates.append((month_entry.path, month))
            else:
                for cand in child_dirs:
                    folder_candidates.append((cand.path, month))
    elif base_month and any(folder_file_snapshot(s.path, ignored)[0] > 0 for s in subdirs):
        # 2. 直接选月份目录，若含索引文件和多个 REQ 子目录，优先保留多个 REQ 子目录
        for cand in subdirs:
            cand_month = infer_online_month(cand.name, default_year) or base_month
            folder_candidates.append((cand.path, cand_month))
    elif has_direct_files:
        # 3. 单 REQ 含附件+直接文件仍只导入自己 1 条（月份层优先于普通 direct-file）
        folder_candidates.append((base, base_month or infer_online_month(base, default_year)))
    else:
        # 4. 普通无月份 root 多个需求子目录，或月份目录无子目录仅有文件
        if subdirs:
            for cand in subdirs:
                cand_month = infer_online_month(cand.name, default_year) or base_month
                folder_candidates.append((cand.path, cand_month))
        elif base_month:
            folder_candidates.append((base, base_month))

    seen_candidates = set()
    for candidate_path, month in folder_candidates:
        candidate_path = os.path.abspath(candidate_path)
        normalized = os.path.normcase(candidate_path)
        if normalized in seen_candidates:
            continue
        seen_candidates.add(normalized)

        if any(
            normalized == svn_path or normalized.startswith(svn_path + os.sep) or svn_path.startswith(normalized + os.sep)
            for svn_path in svn_paths
        ):
            continue
        file_count, modified_at = folder_file_snapshot(candidate_path, ignored)
        if not file_count:
            continue
        relative = os.path.relpath(candidate_path, base)
        if relative in ('.', ''):
            relative = os.path.basename(candidate_path.rstrip(os.sep))
        copies.append({
            'local_path': candidate_path,
            'relative_path': relative,
            'svn_url': '',
            'svn_revision': '',
            'online_month': month,
            'record_kind': infer_record_kind(relative),
            'svn_status': '本地需求文件夹（未关联 SVN）',
            'changed_count': 0,
            'workspace_kind': 'folder',
            'file_count': file_count,
            'source_modified_at': modified_at,
            'doc_names': _top_level_doc_names(candidate_path),
        })

    return sorted(
        copies,
        key=lambda item: (item.get('online_month', ''), item.get('source_modified_at', ''), item.get('relative_path', '')),
        reverse=True,
    )


def checkout(url, target_path):
    clean_url = _remote_svn_url(url)
    target = os.path.abspath(target_path)
    if os.path.exists(target) and os.listdir(target):
        raise ValueError('目标目录已存在且不为空，请更换需求名称或目录。')
    os.makedirs(os.path.dirname(target), exist_ok=True)
    result = run_svn(['checkout', clean_url, target], timeout=900)
    info = working_copy_info(target)
    info['output'] = result['output']
    return info


def update_working_copy(path):
    result = run_svn(['update', os.path.abspath(path)], timeout=900)
    info = working_copy_info(path)
    info.update({'output': result['output'], 'svn_status': svn_status(path)['text']})
    return info


def update_many(paths):
    results = []
    for path in paths:
        try:
            results.append({'path': path, 'ok': True, **update_working_copy(path)})
        except (OSError, ValueError, SvnError, subprocess.TimeoutExpired) as exc:
            results.append({'path': path, 'ok': False, 'error': str(exc)})
    return results


def safe_relative_target(root, relative_path):
    base = os.path.abspath(root)
    target = os.path.abspath(os.path.join(base, str(relative_path or '').strip()))
    if os.path.commonpath((base, target)) != base or target == base:
        raise ValueError('文件必须位于当前 SVN 工作副本内。')
    return target


def add_text_file(root, relative_path, content):
    target = safe_relative_target(root, relative_path)
    if os.path.exists(target):
        raise ValueError('文件已存在，请换一个文件名。')
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, 'w', encoding='utf-8') as stream:
        stream.write(str(content or ''))
    try:
        run_svn(['add', '--parents', target])
    except Exception:
        try:
            os.remove(target)
        except OSError:
            pass
        raise
    return target


def add_existing_files(root, source_paths, relative_folder=''):
    destination = os.path.abspath(root) if not relative_folder else safe_relative_target(root, relative_folder)
    os.makedirs(destination, exist_ok=True)
    copied = []
    for source in source_paths:
        if not os.path.isfile(source):
            continue
        target = safe_relative_target(root, os.path.relpath(os.path.join(destination, os.path.basename(source)), root))
        if os.path.exists(target):
            raise ValueError(f'目标中已存在同名文件：{os.path.basename(source)}')
        shutil.copy2(source, target)
        copied.append(target)
    if not copied:
        raise ValueError('没有可添加的文件。')
    try:
        run_svn(['add', '--parents', '--force', *copied])
    except Exception:
        for target in copied:
            try:
                os.remove(target)
            except OSError:
                pass
        raise
    return copied


def commit_working_copy(path, message):
    """提交整个工作副本（兼容旧入口）。"""
    return commit_paths([os.path.abspath(path)], message, working_copy=path)


def _chunked(items, size=40):
    seq = list(items)
    for index in range(0, len(seq), size):
        yield seq[index:index + size]


def _normalize_existing_paths(paths):
    result = []
    seen = set()
    for path in paths or []:
        target = os.path.abspath(str(path or '').strip())
        if not target or target in seen:
            continue
        if not os.path.exists(target):
            continue
        seen.add(target)
        result.append(target)
    return result


def _normalize_file_paths(paths):
    return [p for p in _normalize_existing_paths(paths) if os.path.isfile(p)]


def changed_paths(working_copy, limit=5000):
    """解析 `svn status`，返回工作副本内有本地改动的路径列表。"""
    root = os.path.abspath(working_copy)
    if not os.path.isdir(root):
        raise ValueError('工作副本路径无效。')
    status = svn_status(root)
    paths = []
    for line in status.get('changes') or []:
        # 标准 8 列状态前缀： "M       path" / "?       path" / "A  +    path"
        if not line or line.startswith('---') or line.startswith('Summary'):
            continue
        if len(line) >= 8:
            candidate = line[8:].strip()
        else:
            candidate = re.sub(r'^[A-Z?!~*\s]+', '', line).strip()
        if not candidate:
            continue
        if ' -> ' in candidate:
            candidate = candidate.split(' -> ', 1)[-1].strip()
        abs_path = candidate if os.path.isabs(candidate) else os.path.abspath(os.path.join(root, candidate))
        if abs_path not in paths:
            paths.append(abs_path)
        if len(paths) >= limit:
            break
    return {
        'clean': status['clean'],
        'paths': paths,
        'text': status['text'],
        'returncode': status['returncode'],
    }


def commit_paths(paths, message, working_copy=None):
    """提交指定路径；paths 可含文件/目录。working_copy 用于回读 info。"""
    text = str(message or '').strip()
    if not text:
        raise ValueError('提交说明不能为空。')
    targets = _normalize_existing_paths(paths)
    if not targets:
        raise ValueError('没有可提交的路径，请先选择文件或确认存在本地改动。')
    base = os.path.abspath(working_copy) if working_copy else os.path.commonpath(targets)
    # 单路径提交整个副本时先检查干净
    if len(targets) == 1 and os.path.isdir(targets[0]):
        status = svn_status(targets[0])
        if status['clean']:
            raise ValueError('工作副本没有可提交的改动。')
    outputs = []
    # Windows 命令行长度限制：分批提交同一说明
    for batch in _chunked(targets, 35):
        result = run_svn(['commit', *batch, '-m', text], timeout=900)
        if result.get('output'):
            outputs.append(result['output'])
    info = {}
    try:
        info = working_copy_info(base)
    except Exception:
        info = {'local_path': base}
    info.update({
        'output': '\n'.join(outputs).strip() or '提交完成',
        'svn_status': svn_status(base)['text'] if os.path.isdir(base) else '',
        'committed_paths': targets,
        'count': len(targets),
    })
    return info


def revert_paths(paths, recursive=True):
    """回滚本地修改（`svn revert`），不接触服务器内容。"""
    targets = _normalize_existing_paths(paths)
    if not targets:
        raise ValueError('没有可回滚的路径。')
    outputs = []
    # 目录用 infinity，文件用 empty 等价于默认
    for batch in _chunked(targets, 35):
        args = ['revert']
        if recursive:
            args.extend(['--depth', 'infinity'])
        args.extend(batch)
        result = run_svn(args, timeout=600)
        if result.get('output'):
            outputs.append(result['output'])
    return {
        'paths': targets,
        'count': len(targets),
        'output': '\n'.join(outputs).strip() or f'已回滚 {len(targets)} 项',
    }


def lock_file(path, message='PengTools 开发锁定'):
    return lock_files([path], message=message)


def lock_files(paths, message='PengTools 开发锁定'):
    files = _normalize_file_paths(paths)
    if not files:
        raise ValueError('SVN 只能锁定文件，请选择一个或多个文件。')
    outputs = []
    note = str(message or 'PengTools 开发锁定').strip() or 'PengTools 开发锁定'
    for batch in _chunked(files, 35):
        result = run_svn(['lock', *batch, '-m', note])
        if result.get('output'):
            outputs.append(result['output'])
    return {
        'path': files[0],
        'paths': files,
        'count': len(files),
        'output': '\n'.join(outputs).strip() or f'已锁定 {len(files)} 个文件',
    }


def unlock_file(path):
    return unlock_files([path])


def unlock_files(paths):
    files = _normalize_file_paths(paths)
    if not files:
        raise ValueError('SVN 只能解锁文件，请选择一个或多个文件。')
    outputs = []
    for batch in _chunked(files, 35):
        result = run_svn(['unlock', *batch])
        if result.get('output'):
            outputs.append(result['output'])
    return {
        'path': files[0],
        'paths': files,
        'count': len(files),
        'output': '\n'.join(outputs).strip() or f'已解锁 {len(files)} 个文件',
    }


def _file_size_text(size):
    value = float(size or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return f'{int(value)} {unit}' if unit == 'B' else f'{value:.1f} {unit}'
        value /= 1024


def _workspace_entry(path, base, is_dir):
    try:
        stat = os.stat(path)
        modified_at = datetime.datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M')
        size = '--' if is_dir else _file_size_text(stat.st_size)
    except OSError:
        modified_at, size = '', '--' if is_dir else ''
    extension = os.path.splitext(path)[1].lower()
    file_type = '文件夹' if is_dir else {
        '.sql': 'SQL 脚本', '.xlsx': 'Excel 工作簿', '.xls': 'Excel 工作簿',
        '.docx': 'Word 文档', '.doc': 'Word 文档', '.txt': '文本文件',
        '.md': 'Markdown', '.pdf': 'PDF 文档', '.json': 'JSON 文件',
        '.xml': 'XML 文件', '.csv': 'CSV 文件', '.zip': '压缩文件',
    }.get(extension, f'{extension[1:].upper()} 文件' if extension else '文件')
    return {
        'path': path, 'relative_path': os.path.relpath(path, base), 'is_dir': is_dir,
        'modified_at': modified_at, 'file_type': file_type, 'size': size,
    }


def workspace_files(root, limit=None):
    base = os.path.abspath(root)
    if not os.path.isdir(base):
        return []
    result = []
    for current, directories, files in os.walk(base):
        directories[:] = [name for name in directories if name != '.svn']
        for name in sorted(directories):
            path = os.path.join(current, name)
            result.append(_workspace_entry(path, base, True))
        for name in sorted(files):
            if name.startswith('~$'):
                continue
            path = os.path.join(current, name)
            result.append(_workspace_entry(path, base, False))
        if limit and len(result) >= limit:
            break
    return result[:limit] if limit else result


def safe_folder_name(value):
    name = unquote(str(value or '').strip())
    name = re.sub(r'[\\/:*?"<>|]+', '_', name).strip(' .')
    return name[:80] or '未命名需求'
