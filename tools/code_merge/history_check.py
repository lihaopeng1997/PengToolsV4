# -*- coding: utf-8 -*-
"""Stage 2：历史合并记录（根目录与子树 svn:mergeinfo）、全状态内存顺序模拟与结构锚定回退核查。

严格遵循设计定稿第 3.3 节与验收场景 11：
- 按 SVN 官方子树合并记录规则，对每个受影响文件自下而上定位最近显式 `svn:mergeinfo` 并按对应子路径核对；
- 多版本同批次修改同一文件时，在内存中按批准版本顺序只读模拟并重新评估所有状态（含 `already_present`、
  `exact_match_ready`、`context_mismatch`、`target_file_missing` 及文件增删），防止 `10 → 20 → 10` 类修订被误跳；
- 仅对本次已批准差异块执行目标上下文与历史阻塞核查；明确排除的差异块（如保留 INT 的环境配置）保留记录并继续
  参与依赖检查，但不再因自身环境差异反复阻塞正常代码；
- 按同一原始差异块 + 所属代码结构（Java 方法/类、Python 函数/类、MyBatis 节点）+ 有序完整上下文建立回退证据链：
  A → B → A 才可判为回退，A → B → C 判为后续演进/待核实；多处命中或缺乏有效上下文一律降级待核实；
- 按 `> min(selected_revs)` 限定目标分支历史核查区间并支持 `Stage2ScanCache` 分页续扫。
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter

from tools.code_merge.diff_hunks import (
    ReadOnlyVirtualTargetFiles,
    STAGE2_LARGE_FILE_MAX_BYTES,
    _find_exact_subsequence_lines,
    _split_lines_exact,
    hunk_post_lines,
    hunk_pre_lines,
    parse_unified_diff_bytes,
)
from tools.code_merge.models import (
    HunkTargetMatch,
    RawDiffHunk,
    RevisionHistoryFinding,
    RevisionSplitAssessment,
    Stage2ScanCache,
    SvnLogEntry,
)
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    cat_file_bytes,
    get_info,
    get_log,
    get_properties,
    get_revision_diff_bytes,
    normalize_repo_rel_path,
)
from tools.text_file_codec import decode_text_bytes

_RANGE_RE = re.compile(r'^(\d+)(?:-(\d+))?(\*)?$')
_DEFAULT_HISTORY_LOG_LIMIT = 80
_MAX_TARGET_DIFF_INSPECTIONS = 25
_METHOD_NAME_IN_LINE_RE = re.compile(r'\b([a-zA-Z_$][A-Za-z0-9_$]*)\s*\(')
_JAVA_CLASS_HDR_RE = re.compile(r'\b(?:class|interface|enum|record)\s+([A-Z][A-Za-z0-9_$]*)\b')
_JAVA_METHOD_HDR_RE = re.compile(
    r'^\s*(?:(?:public|protected|private|static|final|synchronized|abstract|default|native)\s+)*'
    r'(?:<[^>{;]+>\s+)?(?:[A-Za-z_$][\w$.<>\[\],\s?]*?)\s+'
    r'([a-z_$][A-Za-z0-9_$]*)\s*\(([^;{}]*)\)\s*(?:throws\s+[^{;]+)?\{'
)
_JAVA_CONTROL_KW = frozenset({'if', 'else', 'for', 'while', 'switch', 'catch', 'synchronized', 'try'})
_XML_STMT_START_RE = re.compile(r'<(select|insert|update|delete|sql|resultMap)\b[^>]*\bid\s*=\s*"([^"]+)"')
_XML_STMT_END_RE = re.compile(r'</(select|insert|update|delete|sql|resultMap)\s*>')


def parse_mergeinfo_text(text: str) -> dict[str, tuple[tuple[int, int, bool], ...]]:
    """解析 `svn:mergeinfo` 文本为 `{源相对路径: ((start, end, inheritable), ...)}`。"""
    result: dict[str, list[tuple[int, int, bool]]] = {}
    for raw_line in str(text or '').splitlines():
        line = raw_line.strip()
        if not line or ':' not in line:
            continue
        src_path, ranges_str = line.rsplit(':', 1)
        norm_src = normalize_repo_rel_path(src_path)
        entries = result.setdefault(norm_src, [])
        for token in ranges_str.split(','):
            m = _RANGE_RE.match(token.strip())
            if not m:
                continue
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) is not None else start
            inheritable = m.group(3) != '*'
            entries.append((start, end, inheritable))
    return {k: tuple(v) for k, v in result.items()}


def mergeinfo_contains_revision(
    mergeinfo: dict[str, tuple[tuple[int, int, bool], ...]],
    source_rel_path: str,
    revision: int,
    *,
    inherited: bool = False,
) -> bool:
    """检查给定 `svn:mergeinfo` 是否包含指定源路径的指定修订号（区分可继承与非继承 `*` 标记）。"""
    norm_src = normalize_repo_rel_path(source_rel_path)
    rev = int(revision)
    ranges = mergeinfo.get(norm_src, ())
    for start, end, inheritable in ranges:
        if start <= rev <= end:
            if inherited and not inheritable:
                continue
            return True
    return False


def resolve_effective_mergeinfo_for_path(
    wc_mergeinfo: dict[str, dict[str, tuple[tuple[int, int, bool], ...]]],
    source_rel_path: str,
    target_rel_file: str,
    revision: int,
) -> tuple[bool, str, str]:
    """按 SVN 子树合并记录规则（最近显式属性覆盖祖先 + 对应源子路径 + `*` 不可继承）判定单个路径是否记入合并。"""
    norm_src = normalize_repo_rel_path(source_rel_path)
    norm_file = str(target_rel_file or '').replace('\\', '/').strip('/')

    chain: list[str] = []
    if norm_file:
        parts = norm_file.split('/')
        for end_idx in range(len(parts), 0, -1):
            chain.append('/'.join(parts[:end_idx]))
    chain.append('')

    governing_owner: str | None = None
    for candidate in chain:
        if candidate in wc_mergeinfo:
            governing_owner = candidate
            break

    if governing_owner is None:
        return False, '', 'none'

    mi_map = wc_mergeinfo[governing_owner]
    is_inherited = (governing_owner != norm_file)
    expected_src = (
        norm_src
        if governing_owner == ''
        else normalize_repo_rel_path(f'{norm_src}/{governing_owner}')
    )

    if mergeinfo_contains_revision(mi_map, expected_src, revision, inherited=is_inherited):
        return True, governing_owner, ('inherited' if is_inherited else 'explicit')

    if is_inherited and mergeinfo_contains_revision(mi_map, expected_src, revision, inherited=False):
        return False, governing_owner, 'non_inheritable_ignored'

    return False, governing_owner, ('overridden_absent' if governing_owner != '' else 'absent')


def collect_wc_mergeinfo_map(
    target_wc_path: str,
    *,
    cancel_token: SvnCancelToken | None = None,
) -> dict[str, dict[str, tuple[tuple[int, int, bool], ...]]]:
    """只读采集目标工作副本根目录与全部子目录/文件的显式 `svn:mergeinfo`。"""
    abs_wc = os.path.abspath(target_wc_path)
    props = get_properties(abs_wc, recursive=True, cancel_token=cancel_token)
    out: dict[str, dict[str, tuple[tuple[int, int, bool], ...]]] = {}
    for prop in props:
        if prop.name != 'svn:mergeinfo':
            continue
        abs_p = prop.path if os.path.isabs(prop.path) else os.path.abspath(os.path.join(abs_wc, prop.path))
        try:
            rel = os.path.relpath(abs_p, abs_wc)
        except ValueError:
            rel = prop.path
        rel_key = '' if rel in ('.', '') else rel.replace('\\', '/')
        out[rel_key] = parse_mergeinfo_text(prop.value_text)
    return out


# ---------------------------------------------------------------------------
# 结构归属定位与有序完整上下文回退匹配（防不同方法含相同片段误判为同一回退）
# ---------------------------------------------------------------------------


def _significant_lines(lines: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(line for line in lines if line.strip())


def _counter_contains(superset: Counter[str], subset: Counter[str]) -> bool:
    return all(superset[k] >= cnt for k, cnt in subset.items())


def _is_ordered_subsequence(needle: list[str], haystack: list[str]) -> bool:
    if not needle:
        return True
    it = iter(haystack)
    return all(item in it for item in needle)


def _normalize_java_param_types(raw_params: str) -> str:
    """将 Java 方法形参列表规范化为类型签名串（区分同名重载方法，如 `(String)` vs `(ProposalVO)`）。"""
    text = str(raw_params or '').strip()
    if not text:
        return ''
    text = re.sub(r'@[A-Za-z0-9_$.]+(?:\s*\([^)]*\))?', ' ', text)
    parts: list[str] = []
    buf: list[str] = []
    angle = 0
    for ch in text:
        if ch == '<':
            angle += 1
            buf.append(ch)
        elif ch == '>':
            angle = max(0, angle - 1)
            buf.append(ch)
        elif ch == ',' and angle == 0:
            parts.append(''.join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append(''.join(buf).strip())

    types: list[str] = []
    for part in parts:
        p = re.sub(r'\bfinal\b', ' ', part).strip()
        if not p:
            continue
        no_gen = re.sub(r'<[^>]*>', '', p)
        while '<' in no_gen and '>' in no_gen:
            nxt = re.sub(r'<[^<>]*>', '', no_gen)
            if nxt == no_gen:
                break
            no_gen = nxt
        tokens = no_gen.split()
        if not tokens:
            continue
        if len(tokens) >= 2:
            var_tok = tokens[-1]
            extra_arr = '[]' * var_tok.count('[]')
            type_tok = ''.join(tokens[:-1]) + extra_arr
        else:
            type_tok = tokens[0]
        is_varargs = type_tok.endswith('...')
        core = type_tok[:-3] if is_varargs else type_tok
        arr_cnt = core.count('[]')
        base = core.replace('[]', '').rsplit('.', 1)[-1]
        types.append(f'{base}{"[]" * arr_cnt}{"..." if is_varargs else ""}')
    return ','.join(types)


def _locate_enclosing_structure(text: str, rel_path: str, line_no: int) -> str:
    """定位指定行号所属的代码结构（Java Class.method(ParamTypes) / Python Class.def / MyBatis XML node id）。"""
    if not text or line_no <= 0:
        return ''
    ext = os.path.splitext(rel_path)[1].lower()
    lines = text.splitlines()
    if line_no > len(lines):
        return ''

    if ext == '.java':
        depth = 0
        class_stack: list[tuple[str, int]] = []
        active_method: tuple[str, int] | None = None
        pending_sig: str = ''
        for idx, raw in enumerate(lines, start=1):
            clean = re.sub(r'//.*$', '', raw)
            pre = depth
            if active_method is None:
                cm = _JAVA_CLASS_HDR_RE.search(clean)
                if cm:
                    class_stack.append((cm.group(1), pre + max(1, clean.count('{'))))
                    pending_sig = ''
                elif class_stack and pre == class_stack[-1][1]:
                    candidate = f'{pending_sig} {clean}'.strip() if pending_sig else clean
                    mm = _JAVA_METHOD_HDR_RE.match(candidate)
                    if mm and mm.group(1) not in _JAVA_CONTROL_KW:
                        param_sig = _normalize_java_param_types(mm.group(2))
                        active_method = (f'{mm.group(1)}({param_sig})', pre + 1)
                        pending_sig = ''
                    elif '(' in candidate and '{' not in candidate and ';' not in candidate:
                        pending_sig = candidate
                    else:
                        pending_sig = ''
                else:
                    pending_sig = ''
            if idx == line_no:
                cls_name = class_stack[-1][0] if class_stack else ''
                m_sig = active_method[0] if active_method else ''
                if cls_name and m_sig:
                    return f'java:{cls_name}.{m_sig}'
                if cls_name:
                    return f'java:{cls_name}'
                return ''
            depth = max(0, pre + clean.count('{') - clean.count('}'))
            if active_method is not None and depth < active_method[1]:
                active_method = None
            while class_stack and depth < class_stack[-1][1]:
                class_stack.pop()
        return ''

    if ext == '.py':
        try:
            tree = ast.parse(text, filename=rel_path)
        except SyntaxError:
            return ''
        best = ''
        best_span = 10**9
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                s = getattr(node, 'lineno', 0)
                e = getattr(node, 'end_lineno', s)
                if s <= line_no <= e and (e - s) < best_span:
                    best = f'py:{node.name}'
                    best_span = e - s
            elif isinstance(node, ast.ClassDef):
                cs = getattr(node, 'lineno', 0)
                ce = getattr(node, 'end_lineno', cs)
                if cs <= line_no <= ce:
                    best = f'py:{node.name}'
                    best_span = ce - cs
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            s = getattr(sub, 'lineno', 0)
                            e = getattr(sub, 'end_lineno', s)
                            if s <= line_no <= e and (e - s) < best_span:
                                best = f'py:{node.name}.{sub.name}'
                                best_span = e - s
        return best

    if ext == '.xml':
        cur_node = ''
        for idx, raw in enumerate(lines, start=1):
            ms = _XML_STMT_START_RE.search(raw)
            if ms:
                cur_node = f'xml:{ms.group(1)}:{ms.group(2)}'
            if idx == line_no:
                return cur_node
            if _XML_STMT_END_RE.search(raw):
                cur_node = ''
        return ''

    return ''


def _hunk_first_change_line(hunk: RawDiffHunk, *, side: str) -> int:
    cur = max(1, hunk.new_start if side == 'new' else hunk.old_start)
    for raw in hunk.raw_lines:
        if raw.startswith(' '):
            cur += 1
        elif side == 'new' and raw.startswith('+'):
            return cur
        elif side == 'old' and raw.startswith('-'):
            return cur
    return cur


class _RevisionFileTextCache:
    """只读缓存 SVN 指定路径@修订的文本内容；任何读取或解码失败均显式记录，绝不静默降级为通过。"""

    def __init__(self, *, cancel_token: SvnCancelToken | None = None):
        self._cancel_token = cancel_token
        self._cache: dict[tuple[str, int], str | None] = {}
        self.read_errors: list[str] = []
        self._seen_error_keys: set[tuple[str, int]] = set()

    def get_text(self, branch_url: str, rel_path: str, revision: int) -> str | None:
        if not branch_url or not rel_path or revision <= 0:
            return None
        file_url = f'{branch_url.rstrip("/")}/{rel_path.lstrip("/")}'
        key = (file_url, int(revision))
        if key in self._cache:
            return self._cache[key]
        try:
            raw = cat_file_bytes(file_url, revision=revision, peg_revision=revision, cancel_token=self._cancel_token)
            decoded = decode_text_bytes(raw, filename=rel_path, max_size=STAGE2_LARGE_FILE_MAX_BYTES)
            if decoded.get('ok'):
                text = decoded['text']
            else:
                text = None
                if key not in self._seen_error_keys:
                    self._seen_error_keys.add(key)
                    self.read_errors.append(
                        f'解码历史文件 `{rel_path}@r{revision}` 失败（无法可靠确认历史回退归属）：'
                        f'{decoded.get("error") or "编码不可识别或超限"}'
                    )
        except CodeMergeSvnError as exc:
            text = None
            if key not in self._seen_error_keys:
                self._seen_error_keys.add(key)
                self.read_errors.append(
                    f'读取历史文件 `{rel_path}@r{revision}` 失败（无法可靠确认历史回退归属）：{exc}'
                )
        self._cache[key] = text
        return text


def _target_hunk_matches_ordered_context(target_hunk: RawDiffHunk, src_hunk: RawDiffHunk) -> bool:
    """核对完整且有顺序的上下文（禁止仅凭单条相同代码行如 `if (proposal == null)` 判定位置匹配）。"""
    before_ctx = [l.strip() for l in src_hunk.context_before if l.strip()]
    after_ctx = [l.strip() for l in src_hunk.context_after if l.strip()]
    # 缺乏有效上下文时降级为待核实，绝不贸然确认回退
    if not before_ctx and not after_ctx:
        return False

    th_seq = [l[1:].strip() for l in target_hunk.raw_lines if len(l) >= 1 and l[1:].strip()]
    # 若某侧上下文超过 2 行，取贴近变更处的完整有序序列（至少 2 行），确保前后有序一致
    need_before = before_ctx[-3:] if len(before_ctx) >= 2 else before_ctx
    need_after = after_ctx[:3] if len(after_ctx) >= 2 else after_ctx

    if need_before and not _is_ordered_subsequence(need_before, th_seq):
        return False
    if need_after and not _is_ordered_subsequence(need_after, th_seq):
        return False
    # 整体（before + after）也必须保持先后顺序，且至少命中 2 行（或整块仅 1 行文件边界上下文）
    combined = [*need_before, *need_after]
    if not _is_ordered_subsequence(combined, th_seq):
        return False
    return True


def _diff_introduces_hunk(
    target_patches,
    hunk: RawDiffHunk,
    *,
    src_struct: str = '',
    target_url: str = '',
    target_rev: int = 0,
    file_cache: _RevisionFileTextCache | None = None,
) -> bool:
    """按单个目标差异块 + 结构归属 + 有序完整上下文核对是否唯一引入了该源差异块（A → B）。"""
    sig_added = _significant_lines(hunk.added_lines)
    sig_removed = _significant_lines(hunk.removed_lines)
    if not sig_added and not sig_removed:
        return False

    need_add = Counter(sig_added)
    need_rem = Counter(sig_removed)
    hits = 0

    for patch in target_patches:
        if patch.relative_path != hunk.relative_path or patch.parse_error:
            continue
        # 纯删除差异在目标引入时，被删原文存在于 target_rev - 1；其余情况改后片段存在于 target_rev
        probe_rev = (target_rev - 1) if (not sig_added and sig_removed and target_rev > 1) else target_rev
        tgt_text_loaded = False
        tgt_text: str | None = None
        for th in patch.hunks:
            th_add = Counter(_significant_lines(th.added_lines))
            th_rem = Counter(_significant_lines(th.removed_lines))
            delta_ok = False
            if sig_added and sig_removed:
                delta_ok = _counter_contains(th_add, need_add) and _counter_contains(th_rem, need_rem)
            elif sig_added:
                delta_ok = _counter_contains(th_add, need_add)
            elif sig_removed:
                delta_ok = _counter_contains(th_rem, need_rem)
            if not delta_ok:
                continue

            if not tgt_text_loaded:
                tgt_text_loaded = True
                if file_cache is not None and target_url and probe_rev > 0:
                    tgt_text = file_cache.get_text(target_url, hunk.relative_path, probe_rev)
            # P1-05：历史文件读取失败时禁止仅凭 Diff 相似行确认引入证据
            if file_cache is not None and target_url and probe_rev > 0 and tgt_text is None:
                return False

            # P1-04 / P1-05：同时校验结构归属 + 有序完整上下文 + 目标历史文件精确片段唯一命中（== 1）
            struct_checked = False
            if src_struct and tgt_text is not None:
                side = 'new' if sig_added else 'old'
                t_line = _hunk_first_change_line(th, side=side)
                tgt_struct = _locate_enclosing_structure(tgt_text, hunk.relative_path, t_line)
                if not tgt_struct or tgt_struct != src_struct:
                    continue
                struct_checked = True
            has_src_ctx = bool(_significant_lines(hunk.context_before) or _significant_lines(hunk.context_after))
            if has_src_ctx:
                if not _target_hunk_matches_ordered_context(th, hunk):
                    continue
            elif not struct_checked:
                continue
            if tgt_text is not None:
                probe_seq = hunk_post_lines(hunk) if sig_added else hunk_pre_lines(hunk)
                if probe_seq and len(_find_exact_subsequence_lines(_split_lines_exact(tgt_text), probe_seq)) != 1:
                    continue
            hits += 1

    # 多处模糊命中降级为待核实，仅唯一命中返回 True
    return hits == 1


def _diff_reverts_hunk(
    target_patches,
    hunk: RawDiffHunk,
    *,
    src_struct: str = '',
    target_url: str = '',
    target_rev: int = 0,
    file_cache: _RevisionFileTextCache | None = None,
) -> bool:
    """按单个目标差异块 + 结构归属 + 有序完整上下文核对是否唯一回退（A → B → A）；严禁 A → B → C 或跨方法误判。"""
    sig_added = _significant_lines(hunk.added_lines)
    sig_removed = _significant_lines(hunk.removed_lines)
    if not sig_added and not sig_removed:
        return False

    need_undo_add = Counter(sig_added)
    need_restore_rem = Counter(sig_removed)
    hits = 0

    for patch in target_patches:
        if patch.relative_path != hunk.relative_path or patch.parse_error:
            continue
        # 回退提交中，被撤回的行存在于 target_rev - 1（若为纯删除的恢复则存在于 target_rev）
        probe_rev = (target_rev - 1) if (sig_added and target_rev > 1) else target_rev
        tgt_text_loaded = False
        tgt_text: str | None = None
        for th in patch.hunks:
            th_add = Counter(_significant_lines(th.added_lines))
            th_rem = Counter(_significant_lines(th.removed_lines))
            delta_ok = False
            if sig_added and sig_removed:
                delta_ok = _counter_contains(th_rem, need_undo_add) and _counter_contains(th_add, need_restore_rem)
            elif sig_added:
                if _counter_contains(th_rem, need_undo_add):
                    if th_add:
                        removed_syms = {
                            m.group(1)
                            for ln in sig_added
                            for m in _METHOD_NAME_IN_LINE_RE.finditer(ln)
                        }
                        added_syms = {
                            m.group(1)
                            for ln in th_add
                            for m in _METHOD_NAME_IN_LINE_RE.finditer(ln)
                        }
                        if removed_syms and (removed_syms & added_syms):
                            continue
                    delta_ok = True
            elif sig_removed:
                delta_ok = _counter_contains(th_add, need_restore_rem)

            if not delta_ok:
                continue

            if not tgt_text_loaded:
                tgt_text_loaded = True
                if file_cache is not None and target_url and probe_rev > 0:
                    tgt_text = file_cache.get_text(target_url, hunk.relative_path, probe_rev)
            # P1-05：历史文件读取失败时禁止仅凭 Diff 相似行确认回退
            if file_cache is not None and target_url and probe_rev > 0 and tgt_text is None:
                return False

            struct_checked = False
            if src_struct and tgt_text is not None:
                side = 'old' if sig_added else 'new'
                t_line = _hunk_first_change_line(th, side=side)
                tgt_struct = _locate_enclosing_structure(tgt_text, hunk.relative_path, t_line)
                if not tgt_struct or tgt_struct != src_struct:
                    continue
                struct_checked = True
            has_src_ctx = bool(_significant_lines(hunk.context_before) or _significant_lines(hunk.context_after))
            if has_src_ctx:
                if not _target_hunk_matches_ordered_context(th, hunk):
                    continue
            elif not struct_checked:
                continue
            if tgt_text is not None:
                probe_seq = hunk_post_lines(hunk) if sig_added else hunk_pre_lines(hunk)
                if probe_seq and len(_find_exact_subsequence_lines(_split_lines_exact(tgt_text), probe_seq)) != 1:
                    continue
            hits += 1

    return hits == 1


def _other_changes_in_revert_commit(target_patches, reverted_hunks: list[RawDiffHunk]) -> tuple[str, ...]:
    reverted_files = {h.relative_path for h in reverted_hunks}
    expected_removed_by_file: dict[str, Counter[str]] = {}
    expected_added_by_file: dict[str, Counter[str]] = {}
    for h in reverted_hunks:
        expected_removed_by_file.setdefault(h.relative_path, Counter()).update(_significant_lines(h.added_lines))
        expected_added_by_file.setdefault(h.relative_path, Counter()).update(_significant_lines(h.removed_lines))

    others: list[str] = []
    for patch in target_patches:
        if patch.relative_path not in reverted_files:
            others.append(f'其他文件 {patch.relative_path}')
            continue
        exp_rem = Counter(expected_removed_by_file.get(patch.relative_path, Counter()))
        exp_add = Counter(expected_added_by_file.get(patch.relative_path, Counter()))
        extra_added = 0
        extra_removed = 0
        for th in patch.hunks:
            for line in _significant_lines(th.added_lines):
                if exp_add[line] > 0:
                    exp_add[line] -= 1
                else:
                    extra_added += 1
            for line in _significant_lines(th.removed_lines):
                if exp_rem[line] > 0:
                    exp_rem[line] -= 1
                else:
                    extra_removed += 1
        if extra_added or extra_removed:
            others.append(
                f'同文件 {patch.relative_path} 另有其他改动（+{extra_added}/-{extra_removed} 行）'
            )
    return tuple(others)


def check_revisions_history_and_reverts(
    *,
    source_rel_path: str,
    target_url: str,
    target_rel_path: str,
    target_wc_path: str,
    split_assessments: tuple[RevisionSplitAssessment, ...],
    source_url: str = '',
    log_entries_by_rev: dict[int, SvnLogEntry] | None = None,
    history_limit: int = _DEFAULT_HISTORY_LOG_LIMIT,
    max_diff_inspections: int = _MAX_TARGET_DIFF_INSPECTIONS,
    scan_cache: Stage2ScanCache | None = None,
    precomputed_matches: bool = False,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[tuple[RevisionHistoryFinding, ...], tuple[str, ...], bool]:
    """逐版、逐已批准差异块核查目标分支 `svn:mergeinfo`、全状态内存模拟与结构锚定回退证据。"""
    coverage_gaps: list[str] = []
    norm_source_rel = normalize_repo_rel_path(source_rel_path)
    norm_target_rel = normalize_repo_rel_path(target_rel_path)
    if not split_assessments:
        return (), (), False

    ordered_assessments = tuple(sorted(split_assessments, key=lambda a: a.revision))
    min_selected_rev = ordered_assessments[0].revision

    # 1. 读取目标工作副本根目录与全部子树显式 svn:mergeinfo
    wc_mergeinfo: dict[str, dict[str, tuple[tuple[int, int, bool], ...]]] = {}
    mergeinfo_error = ''
    try:
        wc_mergeinfo = collect_wc_mergeinfo_map(target_wc_path, cancel_token=cancel_token)
    except CodeMergeSvnError as exc:
        mergeinfo_error = f'读取目标工作副本 svn:mergeinfo 失败：{exc}'
        coverage_gaps.append(mergeinfo_error)

    root_mi = wc_mergeinfo.get('', {})

    # 2. 按 `> min_selected_rev` 限定目标历史范围并支持分页续扫（P2-01：复用前核对目标分支最新 last_changed_rev）
    history_error = ''
    history_truncated = False
    can_continue_history = False

    cached_history_valid = False
    live_target_info = None
    try:
        live_target_info = get_info(target_url, cancel_token=cancel_token)
    except CodeMergeSvnError as exc:
        history_error = str(exc)
        coverage_gaps.append(f'读取目标分支最新信息失败：{exc}')

    if (
        live_target_info is not None
        and scan_cache is not None
        and scan_cache.target_history_complete
    ):
        cached_max = max(scan_cache.target_logs_by_rev.keys(), default=0)
        if live_target_info.last_changed_rev <= max(cached_max, min_selected_rev):
            cached_history_valid = True
        else:
            # 远端目标分支新增了提交：作废旧历史完成态并重新拉取
            scan_cache.target_history_complete = False
            scan_cache.target_history_next_rev = None
            scan_cache.target_logs_by_rev.clear()
            scan_cache.target_diff_cache.clear()

    if cached_history_valid and scan_cache is not None:
        target_logs = list(scan_cache.target_logs_by_rev.values())
    elif live_target_info is not None:
        try:
            target_head = live_target_info.revision
            if target_head <= min_selected_rev:
                if scan_cache is not None:
                    scan_cache.target_history_complete = True
                target_logs = list(scan_cache.target_logs_by_rev.values()) if scan_cache is not None else []
            else:
                start_rev = (
                    scan_cache.target_history_next_rev
                    if (scan_cache is not None and scan_cache.target_history_next_rev is not None)
                    else target_head
                )
                if start_rev <= min_selected_rev:
                    if scan_cache is not None:
                        scan_cache.target_history_complete = True
                    target_logs = list(scan_cache.target_logs_by_rev.values()) if scan_cache is not None else []
                else:
                    _t_info, batch_logs = get_log(
                        target_url,
                        limit=history_limit,
                        start_revision=start_rev,
                        end_revision=min_selected_rev + 1,
                        stop_on_copy=True,
                        peg_revision=target_head,
                        cancel_token=cancel_token,
                    )
                    if scan_cache is not None:
                        for entry in batch_logs:
                            scan_cache.target_logs_by_rev[entry.revision] = entry
                        target_logs = list(scan_cache.target_logs_by_rev.values())
                    else:
                        target_logs = list(batch_logs)

                    oldest_batch_rev = min((e.revision for e in batch_logs), default=min_selected_rev + 1)
                    if len(batch_logs) >= history_limit and oldest_batch_rev > min_selected_rev + 1:
                        history_truncated = True
                        can_continue_history = True
                        if scan_cache is not None:
                            scan_cache.target_history_next_rev = oldest_batch_rev - 1
                            scan_cache.target_history_complete = False
                    else:
                        if scan_cache is not None:
                            scan_cache.target_history_next_rev = None
                            scan_cache.target_history_complete = True
        except CodeMergeSvnError as exc:
            history_error = str(exc)
            coverage_gaps.append(f'读取目标分支历史日志失败：{exc}')
            target_logs = list(scan_cache.target_logs_by_rev.values()) if scan_cache is not None else []
    else:
        target_logs = list(scan_cache.target_logs_by_rev.values()) if scan_cache is not None else []

    target_diff_cache: dict[int, tuple] = (
        scan_cache.target_diff_cache if scan_cache is not None else {}
    )
    diff_inspections_used = 0
    rev_file_cache = _RevisionFileTextCache(cancel_token=cancel_token)

    def _get_target_patches(t_rev: int):
        nonlocal diff_inspections_used
        if t_rev in target_diff_cache:
            return target_diff_cache[t_rev]
        if diff_inspections_used >= max_diff_inspections:
            return None
        diff_inspections_used += 1
        raw = get_revision_diff_bytes(target_url, t_rev, cancel_token=cancel_token)
        parsed = parse_unified_diff_bytes(raw, revision=t_rev)
        target_diff_cache[t_rev] = parsed
        return parsed

    def _target_log_touches_file(log_entry, rel_file: str) -> bool:
        for cp in log_entry.changed_paths:
            cp_norm = normalize_repo_rel_path(cp.path)
            if cp_norm == norm_target_rel:
                return True
            if cp_norm.startswith(norm_target_rel + '/'):
                sub = cp_norm[len(norm_target_rel) + 1:]
                if sub == rel_file:
                    return True
        return False

    findings: list[RevisionHistoryFinding] = []
    target_logs_asc = sorted(target_logs, key=lambda e: e.revision)
    virtual_wc = None if precomputed_matches else ReadOnlyVirtualTargetFiles(target_wc_path)

    for assessment in ordered_assessments:
        rev = assessment.revision
        approved_set = set(assessment.approved_hunk_ids)
        excluded_set = set(assessment.excluded_hunk_ids)
        all_hunks: list[RawDiffHunk] = [h for p in assessment.files for h in p.hunks]
        # 仅让已批准差异块参与目标上下文与历史阻塞核查；明确排除的块（如保留 INT 的配置）保留记录，不阻塞正常代码！
        active_hunks: list[RawDiffHunk] = [h for h in all_hunks if h.hunk_id in approved_set]
        excluded_hunks: list[RawDiffHunk] = [h for h in all_hunks if h.hunk_id in excluded_set]

        match_by_id: dict[str, HunkTargetMatch] = {m.hunk_id: m for m in assessment.hunk_matches}
        active_rel_files = sorted({h.relative_path for h in active_hunks if h.relative_path})
        log_entry = (log_entries_by_rev or {}).get(rev)

        unverifiable_items: list[str] = []
        for patch in assessment.files:
            if patch.parse_error:
                unverifiable_items.append(f'差异解析异常：{patch.relative_path or f"r{rev}"}')
            if patch.is_binary:
                unverifiable_items.append(f'二进制文件：{patch.relative_path}')
            if patch.has_property_changes:
                prop_desc = ', '.join(patch.property_names) or 'SVN 属性'
                unverifiable_items.append(f'属性变更 {patch.relative_path or "<根目录>"}（{prop_desc}）')
            if not patch.hunks and not patch.is_binary and not patch.has_property_changes and not patch.parse_error:
                unverifiable_items.append(f'无文本差异块的文件变更：{patch.file_action} {patch.relative_path}')
        if log_entry is not None:
            for cp in log_entry.changed_paths:
                cp_norm = normalize_repo_rel_path(cp.path)
                if cp_norm.startswith(norm_source_rel + '/'):
                    sub = cp_norm[len(norm_source_rel) + 1:]
                    if cp.kind == 'dir' or cp.action in ('R',) or cp.copyfrom_path:
                        unverifiable_items.append(f'目录树操作：{cp.action} {sub}')

        # 按 SVN 子树合并记录规则计算已批准文件的有效 mergeinfo
        in_root_mi = mergeinfo_contains_revision(root_mi, norm_source_rel, rev, inherited=False)
        covered_paths: list[str] = []
        mi_details: list[str] = []
        check_targets = active_rel_files or ([''] if not excluded_hunks else [])
        for rf in check_targets:
            covered, owner, mode = resolve_effective_mergeinfo_for_path(
                wc_mergeinfo, norm_source_rel, rf, rev,
            )
            owner_lbl = owner or '<根目录>'
            if covered:
                covered_paths.append(rf or '<根目录>')
                mi_details.append(f'{rf or "<根目录>"}({mode}@{owner_lbl})')
            else:
                if mode == 'non_inheritable_ignored':
                    mi_details.append(f'{rf or "<根目录>"}(祖先{owner_lbl}仅含不可继承*)')
                elif mode == 'overridden_absent':
                    mi_details.append(f'{rf or "<根目录>"}(子树{owner_lbl}显式覆盖未记入)')

        subtree_mi_paths = tuple(p for p in covered_paths if p != '<根目录>')
        effective_mi_covered = bool(covered_paths)
        effective_mi_summary = '；'.join(mi_details[:6])

        evidence: list[str] = []
        if excluded_hunks:
            evidence.append(f'已明确排除 {len(excluded_hunks)} 个差异块（保留目标原状，仍参与依赖检查，不阻塞其余代码）')
        if effective_mi_summary:
            evidence.append(f'有效 svn:mergeinfo：{effective_mi_summary}')
        if unverifiable_items:
            evidence.append(f'未核验的非文本/属性/树变更：{"；".join(unverifiable_items[:5])}')

        # 全版本文本差异块均已明确排除（例如仅改配置文件且选择“保留目标配置”）且无不可分离非文本项 -> 无需写入，不阻塞
        if not active_hunks and excluded_hunks and not unverifiable_items and not history_error and not mergeinfo_error:
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='pending',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                effective_mergeinfo_summary=effective_mi_summary,
                summary=f'r{rev} 的全部 {len(excluded_hunks)} 个差异块均已明确排除（保留目标配置/原状），无需写入。',
                evidence=tuple(evidence),
            ))
            continue

        # 按统一顺序内存模拟结果评估已批准差异块（P1-01 / P1-02：无法应用状态必须独立阻断，不受历史回退证据覆盖！）
        present_list: list[str] = []
        missing_list: list[str] = []
        diverged_list: list[str] = []
        hard_unapplicable_ids: set[str] = set()
        non_text_or_hard_unverifiable: list[str] = list(unverifiable_items)
        _hard_unapplicable_statuses = (
            'target_file_missing',
            'overlapping_hunks',
            'file_too_large',
            'binary_or_unreadable',
            'ambiguous_duplicate_context',
        )
        _native_conflict_ok_statuses = ('context_mismatch', 'ambiguous_duplicate_context')
        for h in active_hunks:
            if virtual_wc is not None and virtual_wc.has_been_simulated(h.relative_path):
                sim_status, sim_line = virtual_wc.assess_hunk_in_memory(h)
                if sim_status == 'already_present':
                    present_list.append(h.hunk_id)
                elif sim_status == 'exact_match_ready':
                    missing_list.append(h.hunk_id)
                    raw_m = match_by_id.get(h.hunk_id)
                    if raw_m is not None and raw_m.status == 'already_present':
                        evidence.append(
                            f'内存只读模拟确认：前序已选版本修改了 {h.relative_path}，差异块 {h.hunk_id} 须按序执行（不可因初始目标相同而跳过）'
                        )
                    elif raw_m is not None and raw_m.status == 'context_mismatch':
                        evidence.append(
                            f'内存只读模拟确认：前序批准版本应用后，差异块 {h.hunk_id} 于第 {sim_line} 行唯一精确匹配'
                        )
                else:
                    diverged_list.append(h.hunk_id)
                    if sim_status in _hard_unapplicable_statuses:
                        hard_unapplicable_ids.add(h.hunk_id)
                    if sim_status not in _native_conflict_ok_statuses:
                        non_text_or_hard_unverifiable.append(f'无法交由三方合并的差异块（{sim_status}）：{h.hunk_id}')
                    if sim_status == 'target_file_missing':
                        msg_miss = (
                            f'目标文件已缺失（{h.hunk_id} 修改 `{h.relative_path}`，须先人工处理文件缺失或树冲突）'
                        )
                        evidence.append(msg_miss)
                        unverifiable_items.append(msg_miss)
                    elif sim_status in ('overlapping_hunks', 'file_too_large', 'binary_or_unreadable', 'ambiguous_duplicate_context'):
                        unverifiable_items.append(f'无法安全应用的差异块（{sim_status}）：{h.hunk_id}')
            else:
                m = match_by_id.get(h.hunk_id)
                if m is None:
                    diverged_list.append(h.hunk_id)
                    hard_unapplicable_ids.add(h.hunk_id)
                    msg_no_m = f'缺少匹配状态的差异块：{h.hunk_id}'
                    unverifiable_items.append(msg_no_m)
                    non_text_or_hard_unverifiable.append(msg_no_m)
                elif m.status == 'already_present':
                    present_list.append(h.hunk_id)
                elif m.status == 'exact_match_ready':
                    missing_list.append(h.hunk_id)
                    if '内存模拟后' in (m.reason or ''):
                        evidence.append(f'统一顺序模拟：{h.hunk_id} {m.reason}')
                else:
                    diverged_list.append(h.hunk_id)
                    if m.status in _hard_unapplicable_statuses:
                        hard_unapplicable_ids.add(h.hunk_id)
                    if m.status not in _native_conflict_ok_statuses:
                        non_text_or_hard_unverifiable.append(f'无法交由三方合并的差异块（{m.status}）：{h.hunk_id}')
                    if m.status == 'target_file_missing':
                        msg_miss = (
                            f'目标文件已缺失（{h.hunk_id} 修改 `{h.relative_path}`，须先人工处理文件缺失或树冲突）'
                        )
                        evidence.append(msg_miss)
                        unverifiable_items.append(msg_miss)
                    elif m.status == 'overlapping_hunks':
                        evidence.append(m.reason)
                        unverifiable_items.append(m.reason)
                    elif m.status in ('file_too_large', 'binary_or_unreadable', 'ambiguous_duplicate_context'):
                        unverifiable_items.append(f'无法安全应用的差异块（{m.status}）：{h.hunk_id}')

        present_ids = tuple(present_list)
        missing_ids = tuple(missing_list)
        diverged_ids = tuple(diverged_list)

        # 仅当非部分拆分、全部差异块均在当前（含模拟）目标中精确存在且无任何未核验非文本/属性/树变更时，才可提示整版可跳过
        if (
            not assessment.is_partial
            and active_hunks
            and len(present_ids) == len(active_hunks)
            and not missing_ids
            and not diverged_ids
            and not unverifiable_items
            and not mergeinfo_error
        ):
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='already_in_target',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                present_hunk_ids=present_ids,
                summary=f'r{rev} 的全部 {len(active_hunks)} 个原始差异块已精确存在于目标工作副本且无未核验属性/二进制变更，可跳过。',
                evidence=tuple(evidence or ['逐块精确比对确认目标代码已完整包含本版全部改动']),
                effective_mergeinfo_summary=effective_mi_summary,
            ))
            continue

        # 按单个已批准差异块 + 结构归属 + 有序完整上下文建立回退证据链
        candidate_hunks = [h for h in active_hunks if h.hunk_id not in set(present_ids)]
        budget_exhausted = False
        diff_read_error = False

        reverted_hunk_list: list[RawDiffHunk] = []
        hunk_first_merges: dict[str, int] = {}
        hunk_reverts: dict[str, int] = {}
        revert_commit_patches: dict[int, tuple] = {}
        reverted_hunks_by_commit: dict[int, list[RawDiffHunk]] = {}
        subsequent_revs_set: set[int] = set()
        reintroduced_after_revert_ids: list[str] = []

        if not history_error and candidate_hunks:
            file_err_before = len(rev_file_cache.read_errors)
            for hunk in candidate_hunks:
                file_logs = [
                    entry for entry in target_logs_asc
                    if entry.revision > rev and _target_log_touches_file(entry, hunk.relative_path)
                ]
                src_struct = ''
                if file_logs and source_url:
                    sig_add_h = _significant_lines(hunk.added_lines)
                    sig_rem_h = _significant_lines(hunk.removed_lines)
                    # 纯删除差异应读取删除前的 rev - 1 源码以定位被删代码所属结构
                    src_probe_rev = (rev - 1) if (not sig_add_h and sig_rem_h and rev > 1) else rev
                    src_text = rev_file_cache.get_text(source_url, hunk.relative_path, src_probe_rev)
                    if src_text:
                        side = 'new' if sig_add_h else 'old'
                        src_struct = _locate_enclosing_structure(
                            src_text, hunk.relative_path, _hunk_first_change_line(hunk, side=side),
                        )

                h_first: int | None = None
                h_revert: int | None = None
                h_reintroduced = False
                for t_entry in file_logs:
                    try:
                        t_patches = _get_target_patches(t_entry.revision)
                    except CodeMergeSvnError as exc:
                        diff_read_error = True
                        coverage_gaps.append(f'读取目标提交 r{t_entry.revision} 差异失败：{exc}')
                        continue
                    if t_patches is None:
                        budget_exhausted = True
                        can_continue_history = True
                        continue

                    if h_first is None:
                        if _diff_introduces_hunk(
                            t_patches, hunk,
                            src_struct=src_struct, target_url=target_url, target_rev=t_entry.revision,
                            file_cache=rev_file_cache,
                        ):
                            h_first = t_entry.revision
                            hunk_first_merges[hunk.hunk_id] = h_first
                            evidence.append(f'差异块 {hunk.hunk_id} 于目标 r{h_first} 首次引入')
                    elif h_revert is None:
                        if _diff_reverts_hunk(
                            t_patches, hunk,
                            src_struct=src_struct, target_url=target_url, target_rev=t_entry.revision,
                            file_cache=rev_file_cache,
                        ):
                            h_revert = t_entry.revision
                            hunk_reverts[hunk.hunk_id] = h_revert
                            revert_commit_patches[h_revert] = t_patches
                            reverted_hunks_by_commit.setdefault(h_revert, []).append(hunk)
                            evidence.append(f'差异块 {hunk.hunk_id} 于目标 r{h_revert} 被撤回（原内容已恢复）')
                    else:
                        subsequent_revs_set.add(t_entry.revision)
                        if _diff_introduces_hunk(
                            t_patches, hunk,
                            src_struct=src_struct, target_url=target_url, target_rev=t_entry.revision,
                            file_cache=rev_file_cache,
                        ):
                            h_reintroduced = True

                if h_first is not None and h_revert is not None:
                    if h_reintroduced:
                        reintroduced_after_revert_ids.append(hunk.hunk_id)
                        evidence.append(f'差异块 {hunk.hunk_id} 在回退后又存在后续重引线索，需人工核实')
                    else:
                        reverted_hunk_list.append(hunk)

            # P1-05：历史文件读取/解码失败必须登记覆盖缺口并降级为 history_incomplete，禁止确认回退
            if len(rev_file_cache.read_errors) > file_err_before:
                diff_read_error = True
                for err_msg in rev_file_cache.read_errors[file_err_before:]:
                    coverage_gaps.append(err_msg)
                    evidence.append(err_msg)

        reverted_hunk_ids = tuple(h.hunk_id for h in reverted_hunk_list)
        first_merge_rev = min(hunk_first_merges.values()) if hunk_first_merges else None
        revert_rev = min(hunk_reverts.values()) if reverted_hunk_list else None
        subsequent_revs = sorted(subsequent_revs_set)

        revert_other_changes_list: list[str] = []
        for r_commit, r_hunks in sorted(reverted_hunks_by_commit.items()):
            patches_for_r = revert_commit_patches.get(r_commit)
            if patches_for_r:
                for note in _other_changes_in_revert_commit(patches_for_r, r_hunks):
                    tagged = f'r{r_commit}: {note}'
                    if tagged not in revert_other_changes_list:
                        revert_other_changes_list.append(tagged)
        revert_other_changes = tuple(revert_other_changes_list)
        if revert_other_changes:
            evidence.append(f'回退提交包含其他修改（恢复时必须保留）：{"；".join(revert_other_changes[:5])}')
        if subsequent_revs:
            evidence.append(
                f'回退之后目标分支另有后续提交：{"、".join(f"r{r}" for r in subsequent_revs[:8])}（重新合入时必须保留）'
            )

        if budget_exhausted:
            coverage_gaps.append(
                f'核查 r{rev} 目标历史时超出单次差异检查预算（上限 {max_diff_inspections} 条），可点击「继续核查剩余范围」续扫。'
            )

        unmerged_only_ids = tuple(
            hid for hid in missing_ids if hid not in set(reverted_hunk_ids) and hid not in hunk_first_merges
        )
        # P1-02：目标文件已缺失/重叠/超限等无法直接应用的差异块（hard_unapplicable_ids）绝不因历史回退证据而被豁免！
        unverifiable_hunk_ids = tuple(
            hid for hid in diverged_ids
            if (hid not in set(reverted_hunk_ids)) or (hid in hard_unapplicable_ids)
        )
        for uhid in unverifiable_hunk_ids:
            if uhid not in hard_unapplicable_ids:
                unverifiable_items.append(f'无法确认的差异块：{uhid}')

        if present_ids or reverted_hunk_ids or unmerged_only_ids or unverifiable_hunk_ids:
            evidence.append(
                f'逐块分类：已保留 {len(present_ids)} / 已撤回 {len(reverted_hunk_ids)} / '
                f'未合入 {len(unmerged_only_ids)} / 无法确认 {len(unverifiable_hunk_ids)}'
            )

        if history_error or mergeinfo_error or budget_exhausted or diff_read_error or history_truncated:
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='history_incomplete',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                first_merge_rev=first_merge_rev,
                revert_rev=revert_rev,
                revert_other_changes=revert_other_changes,
                subsequent_target_revs=tuple(subsequent_revs),
                present_hunk_ids=present_ids,
                missing_hunk_ids=missing_ids,
                diverged_hunk_ids=diverged_ids,
                reverted_hunk_ids=reverted_hunk_ids,
                unverifiable_items=tuple(unverifiable_items),
                effective_mergeinfo_summary=effective_mi_summary,
                summary=f'r{rev} 目标分支历史（r{min_selected_rev + 1}..HEAD）尚未扫描完毕，请继续扫描剩余历史后再确认。',
                evidence=tuple(evidence or [history_error or mergeinfo_error or '目标历史核查达到单批预算，可继续扫描']),
            ))
        elif reverted_hunk_ids and not unverifiable_items and not reintroduced_after_revert_ids:
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='reverted_confirmed',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                first_merge_rev=first_merge_rev,
                revert_rev=revert_rev,
                revert_other_changes=revert_other_changes,
                subsequent_target_revs=tuple(subsequent_revs),
                present_hunk_ids=present_ids,
                missing_hunk_ids=missing_ids,
                diverged_hunk_ids=diverged_ids,
                reverted_hunk_ids=reverted_hunk_ids,
                unverifiable_items=(),
                effective_mergeinfo_summary=effective_mi_summary,
                requires_remerge_confirmation=True,
                summary=(
                    f'r{rev} 有 {len(reverted_hunk_ids)} 个原始差异块经同块证据链确认曾于 r{first_merge_rev} 合入并于 r{revert_rev} 回退，'
                    '须人工确认后才可按最新目标重新预检并仅恢复缺失改动（严禁反向重放整版回退提交）。'
                ),
                evidence=tuple(evidence),
            ))
        elif (
            bool(diverged_ids)
            and not assessment.is_partial
            and not excluded_hunks
            and not effective_mi_covered
            and not hunk_first_merges
            and not reverted_hunk_ids
            and not present_ids
            and not reintroduced_after_revert_ids
            and not non_text_or_hard_unverifiable
        ):
            # Stage 3B S3B-1：纯净未合入整版修订仅存在纯文本上下文分叉 -> 可确认后以单修订 native_merge --accept postpone 进入冲突暂停处置
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='not_merged_conflict_possible',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                present_hunk_ids=(),
                missing_hunk_ids=missing_ids,
                diverged_hunk_ids=diverged_ids,
                unverifiable_items=(),
                effective_mergeinfo_summary=effective_mi_summary,
                summary=(
                    f'r{rev} 尚未合入目标分支，但有 {len(diverged_ids)} 个文本差异块所在位置已有目标修改（可能产生冲突）。'
                    '勾选确认后将独立执行 `svn merge --accept postpone`，遇到实际冲突时暂停交人工或 AI 辅助合并。'
                ),
                evidence=tuple(evidence or [f'仅存在纯文本上下文分叉：{", ".join(diverged_ids[:5])}']),
            ))
        elif (
            unverifiable_items
            or effective_mi_covered
            or bool(hunk_first_merges)
            or bool(diverged_ids)
            or bool(reintroduced_after_revert_ids)
        ):
            if reverted_hunk_ids and unverifiable_items:
                reason = (
                    f'r{rev} 虽有 {len(reverted_hunk_ids)} 个差异块确认被回退，'
                    f'但同版本仍有 {len(unverifiable_items)} 项无法确认的差异/非文本变更'
                    f'（{"；".join(unverifiable_items[:3])}），必须独立核实，禁止直接放行。'
                )
            elif unverifiable_items and active_hunks and len(present_ids) == len(active_hunks):
                reason = (
                    f'r{rev} 的已批准文本差异块虽已存在于目标，但同版本包含未核验的非文本/属性/树变更'
                    f'（{"；".join(unverifiable_items[:3])}），禁止整版跳过，须人工核实。'
                )
            elif unverifiable_items:
                reason = (
                    f'r{rev} 包含无法确认上下文或非文本/属性的变更（{"；".join(unverifiable_items[:3])}），标为「待核实」。'
                )
            elif hunk_first_merges and not reverted_hunk_ids:
                reason = (
                    f'r{rev} 曾于目标 r{first_merge_rev} 合入，但目标后续提交属于业务演进（未恢复原内容 A），'
                    '不按回退处理，标为「待核实」。'
                )
            else:
                reason = (
                    f'r{rev} 在目标中存在合并记录或上下文差异，但缺少完整同块回退证据，标为「待核实」。'
                )
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='needs_verification',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                first_merge_rev=first_merge_rev,
                revert_rev=revert_rev,
                revert_other_changes=revert_other_changes,
                subsequent_target_revs=tuple(subsequent_revs),
                present_hunk_ids=present_ids,
                missing_hunk_ids=missing_ids,
                diverged_hunk_ids=diverged_ids,
                reverted_hunk_ids=reverted_hunk_ids,
                unverifiable_items=tuple(unverifiable_items),
                effective_mergeinfo_summary=effective_mi_summary,
                summary=reason,
                evidence=tuple(evidence or ['目标代码或合并记录存在待核实差异']),
            ))
        elif present_ids and (missing_ids or assessment.is_partial):
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='partially_in_target',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                present_hunk_ids=present_ids,
                missing_hunk_ids=missing_ids,
                effective_mergeinfo_summary=effective_mi_summary,
                summary=(
                    f'r{rev} 已有 {len(present_ids)} 个已批准差异块存在于目标，'
                    + (f'仍有 {len(missing_ids)} 个缺失' if missing_ids else f'另有 {len(excluded_hunks)} 个已排除')
                    + '（仅处理缺失的已批准部分，不登记整版）。'
                ),
                evidence=tuple(evidence or ['逐块比对识别出部分已存在差异块']),
            ))
        else:
            findings.append(RevisionHistoryFinding(
                revision=rev,
                status='pending',
                in_root_mergeinfo=in_root_mi,
                in_subtree_mergeinfo_paths=subtree_mi_paths,
                present_hunk_ids=present_ids,
                missing_hunk_ids=missing_ids,
                effective_mergeinfo_summary=effective_mi_summary,
                summary=f'r{rev} 尚未合入目标，待执行（{len(active_hunks)} 个已批准差异块）。',
                evidence=tuple(evidence),
            ))

        # 若独立调用（未由编排器预计算统一模拟态），推进内部逐块内存只读模拟
        if virtual_wc is not None and findings and findings[-1].status != 'already_in_target':
            virtual_wc.apply_approved_hunks(active_hunks)

    if history_truncated:
        coverage_gaps.append(
            f'目标分支在 r{min_selected_rev} 之后提交超过单批上限（{history_limit} 条），可点击「继续核查剩余范围」分页续扫。'
        )

    return tuple(findings), tuple(coverage_gaps), can_continue_history
