# -*- coding: utf-8 -*-
"""Stage 2：原始统一差异块解析、严格精确匹配核验、混合提交拆分评估与脱敏配置裁决。

严格只读：
- 仅解析 `svn diff -c` 原始字节流并只读对照目标工作副本，不改写任何文件；
- 禁止模糊匹配或忽略上下文偏移；重复上下文、目标漂移或不可分离的属性/树操作一律拦截并暂停。
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re

from tools.code_merge.models import (
    ConfigTriageItem,
    DiffFilePatch,
    HunkTargetMatch,
    RawDiffHunk,
    RevisionSplitAssessment,
    SvnLogEntry,
    ValidationIssue,
)
from tools.code_merge.strict_model_channel import redact_config_diff_lines, redact_model_text
from tools.code_merge.svn_readonly import decode_preview_bytes, normalize_repo_rel_path
from tools.text_file_codec import decode_text_bytes

_HUNK_HEADER_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$')
_PROP_ACTION_RE = re.compile(r'^(Added|Modified|Deleted):\s+(.+?)\s*$')
STAGE2_LARGE_FILE_MAX_BYTES = 16 * 1024 * 1024

_CONFIG_NAME_PATTERNS = (
    '*.yml',
    '*.yaml',
    '*.properties',
    '.env',
    '.env.*',
    '*.env',
    'pom.xml',
    'package.json',
    'package-lock.json',
    'build.gradle',
    'build.gradle.kts',
    'settings.gradle',
    'logback*.xml',
    'log4j*.xml',
    'log4j*.properties',
    'nginx*.conf',
    '*.conf',
    '*.ini',
    'dockerfile',
)


def is_config_file_path(rel_path: str) -> bool:
    """判断路径是否属于需在预检阶段单独脱敏裁决的环境/构建/日志配置文件。"""
    base = os.path.basename(str(rel_path or '').replace('\\', '/')).lower()
    if not base:
        return False
    return any(fnmatch.fnmatchcase(base, pat) for pat in _CONFIG_NAME_PATTERNS)


def hunk_pre_lines(hunk: RawDiffHunk) -> tuple[str, ...]:
    """提取差异块完整精确的前置原文行（保留所有中间上下文行，不做裁剪）。"""
    return tuple(line[1:] for line in hunk.raw_lines if line.startswith((' ', '-')))


def hunk_post_lines(hunk: RawDiffHunk) -> tuple[str, ...]:
    """提取差异块完整精确的目标新文行（保留所有中间上下文行，不做裁剪）。"""
    return tuple(line[1:] for line in hunk.raw_lines if line.startswith((' ', '+')))


def compute_hunk_fingerprint(
    *,
    repo_uuid: str,
    revision: int,
    relative_path: str,
    raw_lines: tuple[str, ...],
    old_no_newline: bool = False,
    new_no_newline: bool = False,
) -> str:
    """计算差异块定位指纹（仅作跨机定位线索，日志绝不保存差异块明文）。"""
    h = hashlib.sha256()
    h.update(f'{repo_uuid}\0{int(revision)}\0{relative_path}\0'.encode('utf-8'))
    for line in raw_lines:
        h.update(line.encode('utf-8', errors='surrogateescape'))
        h.update(b'\n')
    if old_no_newline or new_no_newline:
        h.update(f'EOF_NL:{int(old_no_newline)}:{int(new_no_newline)}'.encode('utf-8'))
    return h.hexdigest()[:32]


def compute_target_file_snapshot_sha256(
    target_wc_path: str,
    relative_path: str,
    *,
    chunk_bytes: int = 65536,
) -> str:
    """流式计算目标工作副本指定文件的完整内容快照 SHA-256 指纹（不受 2 MiB 截断限制）。

    文件不存在返回 `__MISSING__`，目录返回 `__DIR__`，越界返回 `__OUT_OF_BOUNDS__`，不可读返回 `__UNREADABLE__`。
    """
    rel = str(relative_path or '').replace('\\', '/').lstrip('/')
    wc_abs = os.path.abspath(target_wc_path)
    abs_path = os.path.normpath(os.path.join(wc_abs, rel))
    try:
        if os.path.commonpath([wc_abs, os.path.abspath(abs_path)]) != wc_abs:
            return '__OUT_OF_BOUNDS__'
    except ValueError:
        return '__OUT_OF_BOUNDS__'
    if not os.path.exists(abs_path):
        return '__MISSING__'
    if os.path.isdir(abs_path):
        return '__DIR__'
    try:
        hasher = hashlib.sha256()
        with open(abs_path, 'rb') as stream:
            while True:
                chunk = stream.read(chunk_bytes)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()[:32]
    except OSError:
        return '__UNREADABLE__'


def _split_lines_exact(text: str) -> list[str]:
    """按换行切分文本行，严格保留每行首尾空白字符（含缩进与行尾空格）。"""
    if not text:
        return []
    return text.splitlines()


def _decode_unified_diff_lines(diff_bytes: bytes) -> list[str]:
    """按 SVN 文件区块（Index:/Property changes on:）分别探测编码，防止同次提交混有 UTF-8 BOM 与 GB18030 时串码。"""
    raw_lines = diff_bytes.splitlines()
    blocks: list[list[bytes]] = []
    cur: list[bytes] = []
    n = len(raw_lines)
    for i, bl in enumerate(raw_lines):
        is_new_index = (
            bl.startswith(b'Index: ')
            and i + 1 < n
            and raw_lines[i + 1].startswith(b'==========')
        )
        is_prop_hdr = (
            bl.startswith(b'Property changes on: ')
            and i + 1 < n
            and raw_lines[i + 1].startswith(b'__________')
        )
        if (is_new_index or is_prop_hdr) and cur:
            blocks.append(cur)
            cur = []
        cur.append(bl)
    if cur:
        blocks.append(cur)
    out: list[str] = []
    for blk in blocks:
        blk_text, _enc = decode_preview_bytes(b'\n'.join(blk))
        out.extend(blk_text.splitlines())
    return out


def parse_unified_diff_bytes(
    diff_bytes: bytes,
    *,
    revision: int,
    repo_uuid: str = '',
    file_actions: dict[str, str] | None = None,
) -> tuple[DiffFilePatch, ...]:
    """解析 `svn diff -c <rev>` 原始字节流为结构化文件差异与原始差异块。"""
    if not diff_bytes:
        return ()
    lines = _decode_unified_diff_lines(diff_bytes)
    raw_sha = hashlib.sha256(diff_bytes).hexdigest()[:24]

    # 按 Index: 或 Property changes on: 切分文件区块
    file_records: dict[str, dict] = {}
    file_order: list[str] = []

    def _ensure_rec(path: str) -> dict:
        norm = str(path or '').replace('\\', '/').lstrip('/')
        if norm not in file_records:
            action = (file_actions or {}).get(norm, 'M')
            file_records[norm] = {
                'relative_path': norm,
                'file_action': action,
                'is_binary': False,
                'has_property_changes': False,
                'property_names': [],
                'hunks': [],
                'saw_file_headers': False,
                'parse_errors': [],
            }
            file_order.append(norm)
        return file_records[norm]

    i = 0
    n = len(lines)
    current_rec: dict | None = None
    global_errors: list[str] = []

    while i < n:
        line = lines[i]
        if line.startswith('Index: '):
            rel = line[len('Index: '):].strip().replace('\\', '/').lstrip('/')
            current_rec = _ensure_rec(rel)
            i += 1
            if i < n and lines[i].startswith('====='):
                i += 1
            continue

        if line.startswith('Property changes on: '):
            rel = line[len('Property changes on: '):].strip().replace('\\', '/').lstrip('/')
            if rel == '.':
                rel = ''
            prop_rec = _ensure_rec(rel)
            prop_rec['has_property_changes'] = True
            current_rec = None
            i += 1
            if i < n and lines[i].startswith('_____'):
                i += 1
            while i < n and not lines[i].startswith(('Index: ', 'Property changes on: ')):
                m_prop = _PROP_ACTION_RE.match(lines[i])
                if m_prop:
                    pname = m_prop.group(2).strip()
                    if pname and pname not in prop_rec['property_names']:
                        prop_rec['property_names'].append(pname)
                i += 1
            continue

        if current_rec is not None:
            if 'Cannot display: file marked as a binary type.' in line:
                current_rec['is_binary'] = True
                i += 1
                continue

            if line.startswith('--- ') and i + 1 < n and lines[i + 1].startswith('+++ '):
                old_hdr = line
                new_hdr = lines[i + 1]
                current_rec['saw_file_headers'] = True
                if '(nonexistent)' in old_hdr:
                    current_rec['file_action'] = 'A'
                elif '(nonexistent)' in new_hdr:
                    current_rec['file_action'] = 'D'
                i += 2
                continue

            m_hunk = _HUNK_HEADER_RE.match(line)
            if m_hunk:
                old_start = int(m_hunk.group(1))
                old_count = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                new_start = int(m_hunk.group(3))
                new_count = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
                header = line
                i += 1

                # 严格按差异块头部声明的新旧行数（old_count / new_count）解析，
                # 避免源码删除 `-- SQL 注释` 生成的 `--- ` 或新增 `++` 生成的 `+++ ` 提前截断差异块。
                raw_hunk_lines: list[str] = []
                old_seen = 0
                new_seen = 0
                old_no_newline = False
                new_no_newline = False
                last_tag = ''
                unexpected_line = ''

                while i < n and (old_seen < old_count or new_seen < new_count):
                    hl = lines[i]
                    if hl.startswith('\\ No newline at end of file'):
                        if last_tag == '-':
                            old_no_newline = True
                        elif last_tag == '+':
                            new_no_newline = True
                        elif last_tag == ' ':
                            old_no_newline = True
                            new_no_newline = True
                        i += 1
                        continue
                    if hl.startswith(' '):
                        if old_seen < old_count and new_seen < new_count:
                            raw_hunk_lines.append(hl)
                            old_seen += 1
                            new_seen += 1
                            last_tag = ' '
                            i += 1
                            continue
                        unexpected_line = hl
                        break
                    if hl.startswith('-'):
                        if old_seen < old_count:
                            raw_hunk_lines.append(hl)
                            old_seen += 1
                            last_tag = '-'
                            i += 1
                            continue
                        unexpected_line = hl
                        break
                    if hl.startswith('+'):
                        if new_seen < new_count:
                            raw_hunk_lines.append(hl)
                            new_seen += 1
                            last_tag = '+'
                            i += 1
                            continue
                        unexpected_line = hl
                        break
                    unexpected_line = hl
                    break

                # 差异块最后一行之后若紧跟 `\ No newline at end of file`，完整保留其末尾换行状态
                while i < n and lines[i].startswith('\\ No newline at end of file'):
                    if last_tag == '-':
                        old_no_newline = True
                    elif last_tag == '+':
                        new_no_newline = True
                    elif last_tag == ' ':
                        old_no_newline = True
                        new_no_newline = True
                    i += 1

                if old_seen != old_count or new_seen != new_count:
                    detail = f'（中断于：{unexpected_line[:60]!r}）' if unexpected_line else '（疑似差异流提前截断）'
                    current_rec['parse_errors'].append(
                        f'差异块 {header} 行数校验失败：声明 -{old_count}/+{new_count}，实际 -{old_seen}/+{new_seen}{detail}'
                    )

                # 拆分前导上下文、删除行、新增行与尾随上下文
                ctx_before: list[str] = []
                idx_first_change = 0
                while idx_first_change < len(raw_hunk_lines) and raw_hunk_lines[idx_first_change].startswith(' '):
                    ctx_before.append(raw_hunk_lines[idx_first_change][1:])
                    idx_first_change += 1

                ctx_after: list[str] = []
                idx_last_change = len(raw_hunk_lines) - 1
                while idx_last_change >= idx_first_change and raw_hunk_lines[idx_last_change].startswith(' '):
                    ctx_after.append(raw_hunk_lines[idx_last_change][1:])
                    idx_last_change -= 1
                ctx_after.reverse()

                removed = tuple(l[1:] for l in raw_hunk_lines if l.startswith('-'))
                added = tuple(l[1:] for l in raw_hunk_lines if l.startswith('+'))
                raw_tuple = tuple(raw_hunk_lines)

                hunk_idx = len(current_rec['hunks']) + 1
                rel_path = current_rec['relative_path']
                hunk_id = f'r{int(revision)}:{rel_path}#H{hunk_idx}'
                fp = compute_hunk_fingerprint(
                    repo_uuid=repo_uuid,
                    revision=revision,
                    relative_path=rel_path,
                    raw_lines=raw_tuple,
                    old_no_newline=old_no_newline,
                    new_no_newline=new_no_newline,
                )
                current_rec['hunks'].append(RawDiffHunk(
                    hunk_id=hunk_id,
                    revision=int(revision),
                    relative_path=rel_path,
                    hunk_index=hunk_idx,
                    old_start=old_start,
                    old_count=old_count,
                    new_start=new_start,
                    new_count=new_count,
                    header=header,
                    raw_lines=raw_tuple,
                    context_before=tuple(ctx_before),
                    removed_lines=removed,
                    added_lines=added,
                    context_after=tuple(ctx_after),
                    fingerprint=fp,
                    is_config_file=is_config_file_path(rel_path),
                    file_action=current_rec['file_action'],
                    old_no_newline=old_no_newline,
                    new_no_newline=new_no_newline,
                ))
                continue

            # 位于文件区块内、但既不是已知 SVN 元信息行又不是空行的未识别内容 -> 记录解析异常（禁止静默忽略）
            if line.strip() and not line.startswith(('svn:mime-type', '_____', '=====')):
                current_rec['parse_errors'].append(
                    f'文件 `{current_rec["relative_path"]}` 出现无法识别的差异行：{line[:80]!r}'
                )
        elif line.strip():
            global_errors.append(f'差异流头部存在无法归属到文件的异常内容：{line[:80]!r}')

        i += 1

    patches: list[DiffFilePatch] = []
    for rel in file_order:
        rec = file_records[rel]
        if rec['saw_file_headers'] and not rec['hunks'] and not rec['is_binary']:
            rec['parse_errors'].append(
                f'文件 `{rec["relative_path"]}` 存在差异文件头但未解析出任何差异块，疑似差异不完整。'
            )
        patches.append(DiffFilePatch(
            revision=int(revision),
            relative_path=rec['relative_path'],
            file_action=rec['file_action'],
            is_binary=rec['is_binary'],
            is_config_file=is_config_file_path(rec['relative_path']),
            has_property_changes=rec['has_property_changes'],
            property_names=tuple(rec['property_names']),
            hunks=tuple(rec['hunks']),
            raw_diff_sha256=raw_sha,
            parse_error='；'.join(rec['parse_errors']),
        ))

    if global_errors or (diff_bytes.strip() and not patches):
        err_msg = '；'.join(global_errors) or 'SVN 返回非空差异但未能解析出任何有效文件区块。'
        patches.append(DiffFilePatch(
            revision=int(revision),
            relative_path='',
            file_action='M',
            raw_diff_sha256=raw_sha,
            parse_error=err_msg,
        ))
    return tuple(patches)


def validate_patches_against_log_entry(
    patches: tuple[DiffFilePatch, ...],
    *,
    log_entry: SvnLogEntry | None,
    source_rel_path: str = '',
) -> tuple[str, ...]:
    """核对解析出的文件清单、变更类型与 SVN 日志记录是否一致；任何解析错误或缺失均返回阻塞原因。"""
    errors: list[str] = []
    for patch in patches:
        if patch.parse_error:
            loc = patch.relative_path or f'r{patch.revision}'
            errors.append(f'r{patch.revision} 差异解析不完整（{loc}）：{patch.parse_error}')

    if log_entry is None or not source_rel_path:
        return tuple(errors)

    norm_src = normalize_repo_rel_path(source_rel_path)
    patch_by_path = {p.relative_path: p for p in patches if p.relative_path}

    for cp in log_entry.changed_paths:
        cp_norm = normalize_repo_rel_path(cp.path)
        if cp_norm == norm_src:
            continue
        if not cp_norm.startswith(norm_src + '/'):
            continue
        rel_f = cp_norm[len(norm_src) + 1:]
        if cp.kind == 'dir':
            continue
        matched = patch_by_path.get(rel_f)
        if matched is None:
            # 仅在明确无文本且无属性修改（如纯空文件占位）外，缺失文件一律阻塞核实
            if cp.text_mods is False and cp.prop_mods is False:
                continue
            errors.append(
                f'r{log_entry.revision} 日志记录了文件 `{rel_f}`（{cp.action}），但统一差异解析结果中缺失该文件，疑似差异截断或格式异常。'
            )
            continue
        # 核对变更类型一致性（A/D 与实际 diff 头不符时提示阻塞）
        if cp.action in ('A', 'D') and matched.file_action not in (cp.action, 'R') and matched.hunks:
            errors.append(
                f'r{log_entry.revision} 文件 `{rel_f}` 日志动作（{cp.action}）与解析差异动作（{matched.file_action}）不一致。'
            )
    return tuple(errors)


def _find_exact_subsequence_lines(haystack: list[str], needle: tuple[str, ...]) -> tuple[int, ...]:
    """在目标文件行列表中查找 needle 的全部严格逐行精确匹配位置（1-based 起始行号）。"""
    m = len(needle)
    if m == 0:
        return ()
    n = len(haystack)
    if m > n:
        return ()
    needle_list = list(needle)
    first = needle_list[0]
    matches: list[int] = []
    for idx in range(0, n - m + 1):
        if haystack[idx] == first and haystack[idx:idx + m] == needle_list:
            matches.append(idx + 1)
    return tuple(matches)


def assess_hunk_against_lines(
    hunk: RawDiffHunk,
    target_lines: list[str] | None,
    target_has_trailing_nl: bool,
    *,
    exists: bool,
    simulated: bool = False,
    strip_bom_on_line1: bool = False,
) -> HunkTargetMatch:
    """只读对照目标行序列（本地磁盘或按序内存模拟态）对单条原始差异块做严格精确匹配核验。"""
    rel = hunk.relative_path.replace('\\', '/').lstrip('/')
    pre = hunk_pre_lines(hunk)
    post = hunk_post_lines(hunk)
    if strip_bom_on_line1:
        if hunk.old_start == 1 and pre and pre[0].startswith('\ufeff'):
            pre = (pre[0][1:], *pre[1:])
        if hunk.new_start == 1 and post and post[0].startswith('\ufeff'):
            post = (post[0][1:], *post[1:])
    is_new_file_hunk = (hunk.old_start == 0 and hunk.old_count == 0)
    is_delete_file_hunk = (hunk.new_start == 0 and hunk.new_count == 0)
    sim_tag = '（按前序批准版本内存模拟后）' if simulated else ''

    if not exists or target_lines is None:
        if is_new_file_hunk:
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='exact_match_ready',
                match_lines=(1,),
                reason=f'目标文件尚不存在{sim_tag}，符合新增文件精确落盘条件。',
                can_apply_exact=True,
            )
        if is_delete_file_hunk:
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='already_present',
                reason=f'目标文件已不存在{sim_tag}（与删除结果一致，仍需结合历史核查确认）。',
                can_apply_exact=False,
            )
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='target_file_missing',
            reason=f'目标工作副本中缺少对应文件{sim_tag}，无法精确应用该修改差异块。',
            can_apply_exact=False,
        )

    if is_new_file_hunk:
        if tuple(target_lines) == post and target_has_trailing_nl == (not hunk.new_no_newline):
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='already_present',
                already_present_lines=(1,),
                reason=f'目标文件已存在完全一致的新增文件内容（含末尾换行状态）{sim_tag}。',
                can_apply_exact=False,
            )
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='context_mismatch',
            reason=f'源端为新增文件，但目标已存在同名且内容/末尾换行不同的文件{sim_tag}，禁止覆盖。',
            can_apply_exact=False,
        )

    if is_delete_file_hunk:
        if tuple(target_lines) == pre and target_has_trailing_nl == (not hunk.old_no_newline):
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='exact_match_ready',
                match_lines=(1,),
                reason=f'目标文件内容与待删除原文逐行一致（含末尾换行状态）{sim_tag}。',
                can_apply_exact=True,
            )
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='context_mismatch',
            reason=f'待删除文件在目标中已被修改{sim_tag}，与源删除前原文不一致。',
            can_apply_exact=False,
        )

    def _eof_nl_matches(start_line_1based: int, seq_len: int, expect_no_nl: bool) -> bool:
        if not expect_no_nl and not (hunk.old_no_newline or hunk.new_no_newline):
            return True
        reaches_eof = (start_line_1based - 1 + seq_len) == len(target_lines)
        if not reaches_eof:
            return not expect_no_nl
        return target_has_trailing_nl == (not expect_no_nl)

    raw_pre_matches = _find_exact_subsequence_lines(target_lines, pre)
    pre_matches = tuple(
        ln for ln in raw_pre_matches
        if _eof_nl_matches(ln, len(pre), hunk.old_no_newline)
    )
    post_differs = (post != pre) or (hunk.old_no_newline != hunk.new_no_newline)
    raw_post_matches = _find_exact_subsequence_lines(target_lines, post) if (post and post_differs) else ()
    post_matches = tuple(
        ln for ln in raw_post_matches
        if _eof_nl_matches(ln, len(post), hunk.new_no_newline)
    )

    if len(pre_matches) == 1 and len(post_matches) == 0:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='exact_match_ready',
            match_lines=pre_matches,
            reason=f'目标文件第 {pre_matches[0]} 行唯一精确匹配原文与完整上下文{sim_tag}。',
            can_apply_exact=True,
        )

    if len(pre_matches) >= 2:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='ambiguous_duplicate_context',
            match_lines=pre_matches,
            reason=f'目标文件存在 {len(pre_matches)} 处相同上下文（行 {pre_matches[:5]}）{sim_tag}，禁止按首处命中。',
            can_apply_exact=False,
        )

    if len(pre_matches) == 0 and len(post_matches) == 1:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='already_present',
            already_present_lines=post_matches,
            reason=f'目标文件第 {post_matches[0]} 行已精确包含该差异块的目标代码{sim_tag}。',
            can_apply_exact=False,
        )

    if len(pre_matches) == 0 and len(post_matches) >= 2:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='ambiguous_duplicate_context',
            already_present_lines=post_matches,
            reason=f'目标文件存在 {len(post_matches)} 处相同目标片段（行 {post_matches[:5]}）{sim_tag}，无法自动消歧。',
            can_apply_exact=False,
        )

    if len(pre_matches) == 1 and len(post_matches) >= 1:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='ambiguous_duplicate_context',
            match_lines=pre_matches,
            already_present_lines=post_matches,
            reason=f'目标文件同时命中原文与改后文本{sim_tag}，需人工核实避免重复合入。',
            can_apply_exact=False,
        )

    return HunkTargetMatch(
        hunk_id=hunk.hunk_id,
        revision=hunk.revision,
        relative_path=rel,
        status='context_mismatch',
        reason=f'目标文件上下文不匹配（需要模糊匹配或已存在冲突改动）{sim_tag}，部分合入模式禁止模糊落盘。',
        can_apply_exact=False,
    )


def assess_hunk_against_target(
    hunk: RawDiffHunk,
    target_wc_path: str,
    *,
    max_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES,
) -> HunkTargetMatch:
    """只读对照当前目标工作副本文件，对单条原始差异块做严格精确匹配核验（绝不模糊匹配）。"""
    rel = hunk.relative_path.replace('\\', '/').lstrip('/')
    abs_path = os.path.normpath(os.path.join(target_wc_path, rel))
    # 路径逃逸护栏：确保相对路径不会越出目标工作副本
    wc_abs = os.path.abspath(target_wc_path)
    try:
        if os.path.commonpath([wc_abs, os.path.abspath(abs_path)]) != wc_abs:
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='binary_or_unreadable',
                reason='差异块路径超出目标工作副本边界，已拒绝。',
                can_apply_exact=False,
            )
    except ValueError:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='binary_or_unreadable',
            reason='差异块路径非法，已拒绝。',
            can_apply_exact=False,
        )

    if not os.path.exists(abs_path):
        return assess_hunk_against_lines(hunk, None, False, exists=False)

    if os.path.isdir(abs_path):
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='binary_or_unreadable',
            reason='目标路径是目录而非文本文件。',
            can_apply_exact=False,
        )

    try:
        with open(abs_path, 'rb') as stream:
            raw = stream.read(max_file_bytes + 1)
    except OSError as exc:
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='binary_or_unreadable',
            reason=f'无法读取目标文件：{exc}',
            can_apply_exact=False,
        )

    if len(raw) > max_file_bytes:
        limit_mb = max_file_bytes / (1024 * 1024)
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='file_too_large',
            reason=f'目标文件超过 Stage 2 单文件精确匹配上限（{limit_mb:.1f} MiB），暂停自动判断并交由人工处理。',
            can_apply_exact=False,
        )

    decoded = decode_text_bytes(raw, filename=rel, max_size=max_file_bytes)
    if not decoded.get('ok'):
        return HunkTargetMatch(
            hunk_id=hunk.hunk_id,
            revision=hunk.revision,
            relative_path=rel,
            status='binary_or_unreadable',
            reason=str(decoded.get('error') or '目标文件为二进制或编码不可读，无法文本精确匹配。'),
            can_apply_exact=False,
        )

    target_text = decoded['text']
    target_lines = _split_lines_exact(target_text)
    target_has_trailing_nl = bool(target_text) and target_text.endswith(('\n', '\r'))
    return assess_hunk_against_lines(
        hunk,
        target_lines,
        target_has_trailing_nl,
        exists=True,
        strip_bom_on_line1=(decoded.get('encoding') == 'utf-8-sig'),
    )


class ReadOnlyVirtualTargetFiles:
    """在内存中按批准版本顺序逐块模拟目标文件状态，统一供拆分核验、历史核查、依赖分析与界面展示复用。

    关键不变式（P1-01）：
    - 同一文件内已精确存在的差异块（`already_present`）单独跳过，绝不放弃同一文件其余可精确应用差异块的模拟；
    - 存在上下文不匹配、重复上下文、重叠或超限的差异块绝不静默应用，而是保留阻塞/待核实状态；
    - 全程纯内存只读，绝不修改本地目标工作副本。
    """

    def __init__(self, target_wc_path: str, *, max_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES):
        self._wc_abs = os.path.abspath(target_wc_path)
        self._max_file_bytes = max_file_bytes
        # state 值：
        #   ('ok', lines, has_trailing_nl)
        #   ('missing', None, False)
        #   ('too_large', err_msg, False)
        #   ('unreadable', err_msg, False)
        self._state: dict[str, tuple[str, object, bool]] = {}
        self._encodings: dict[str, str] = {}
        self._modified_files: set[str] = set()

    def _load(self, rel_path: str) -> tuple[str, object, bool]:
        rel = str(rel_path or '').replace('\\', '/').lstrip('/')
        if rel in self._state:
            return self._state[rel]
        abs_path = os.path.normpath(os.path.join(self._wc_abs, rel))
        try:
            if os.path.commonpath([self._wc_abs, os.path.abspath(abs_path)]) != self._wc_abs:
                st = ('unreadable', '差异块路径超出目标工作副本边界，已拒绝。', False)
                self._state[rel] = st
                return st
        except ValueError:
            st = ('unreadable', '差异块路径非法，已拒绝。', False)
            self._state[rel] = st
            return st
        if not os.path.exists(abs_path):
            st = ('missing', None, False)
            self._state[rel] = st
            return st
        if os.path.isdir(abs_path):
            st = ('unreadable', '目标路径是目录而非文本文件。', False)
            self._state[rel] = st
            return st
        try:
            with open(abs_path, 'rb') as stream:
                raw = stream.read(self._max_file_bytes + 1)
        except OSError as exc:
            st = ('unreadable', f'无法读取目标文件：{exc}', False)
            self._state[rel] = st
            return st
        if len(raw) > self._max_file_bytes:
            limit_mb = self._max_file_bytes / (1024 * 1024)
            st = (
                'too_large',
                f'目标文件超过 Stage 2 单文件精确匹配与模拟上限（{limit_mb:.1f} MiB），暂停自动判断并交由人工处理。',
                False,
            )
            self._state[rel] = st
            return st
        decoded = decode_text_bytes(raw, filename=rel, max_size=self._max_file_bytes)
        if not decoded.get('ok'):
            st = ('unreadable', str(decoded.get('error') or '目标文件为二进制或编码不可读，无法文本精确匹配。'), False)
            self._state[rel] = st
            return st
        txt = decoded['text']
        self._encodings[rel] = str(decoded.get('encoding') or '')
        st = ('ok', _split_lines_exact(txt), bool(txt) and txt.endswith(('\n', '\r')))
        self._state[rel] = st
        return st

    def has_been_simulated(self, rel_path: str) -> bool:
        rel = str(rel_path or '').replace('\\', '/').lstrip('/')
        return rel in self._modified_files

    def assess_hunk_match(self, hunk: RawDiffHunk) -> HunkTargetMatch:
        rel = hunk.relative_path.replace('\\', '/').lstrip('/')
        kind, payload, has_nl = self._load(rel)
        simulated = rel in self._modified_files
        if kind == 'too_large':
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='file_too_large',
                reason=str(payload),
                can_apply_exact=False,
            )
        if kind == 'unreadable':
            return HunkTargetMatch(
                hunk_id=hunk.hunk_id,
                revision=hunk.revision,
                relative_path=rel,
                status='binary_or_unreadable',
                reason=str(payload),
                can_apply_exact=False,
            )
        if kind == 'missing':
            return assess_hunk_against_lines(hunk, None, False, exists=False, simulated=simulated)
        return assess_hunk_against_lines(
            hunk,
            payload,  # type: ignore[arg-type]
            has_nl,
            exists=True,
            simulated=simulated,
            strip_bom_on_line1=(self._encodings.get(rel) == 'utf-8-sig'),
        )

    def assess_hunk_in_memory(self, hunk: RawDiffHunk) -> tuple[str, int | None]:
        m = self.assess_hunk_match(hunk)
        if m.status == 'exact_match_ready' and m.match_lines:
            return m.status, m.match_lines[0]
        if m.status == 'already_present' and m.already_present_lines:
            return m.status, m.already_present_lines[0]
        return m.status, None

    def apply_approved_hunks(self, approved_hunks: list[RawDiffHunk]) -> dict[str, str]:
        """逐块模拟已批准差异块：单块 `already_present` 单独跳过，其余非重叠 `exact_match_ready` 块继续模拟。

        返回因目标行区间重叠而被暂停跳过的 `{hunk_id: reason}`（供上层阻断核查，绝不静默放行）。
        """
        overlapping_skipped: dict[str, str] = {}
        by_file: dict[str, list[RawDiffHunk]] = {}
        for h in approved_hunks:
            by_file.setdefault(h.relative_path.replace('\\', '/').lstrip('/'), []).append(h)

        for rel, hunks in by_file.items():
            if len(hunks) == 1 and hunks[0].old_start == 0 and hunks[0].old_count == 0:
                m = self.assess_hunk_match(hunks[0])
                if m.status == 'exact_match_ready':
                    self._state[rel] = ('ok', list(hunk_post_lines(hunks[0])), not hunks[0].new_no_newline)
                    self._modified_files.add(rel)
                continue
            if len(hunks) == 1 and hunks[0].new_start == 0 and hunks[0].new_count == 0:
                m = self.assess_hunk_match(hunks[0])
                if m.status == 'exact_match_ready':
                    self._state[rel] = ('missing', None, False)
                    self._modified_files.add(rel)
                continue

            kind, payload, has_nl = self._load(rel)
            if kind != 'ok' or not isinstance(payload, list):
                continue
            lines = list(payload)
            planned: list[tuple[int, int, tuple[str, ...], bool, bool, str]] = []
            saw_already_present = False
            saw_unapplicable = False
            for hunk in hunks:
                m = self.assess_hunk_match(hunk)
                if m.status == 'already_present':
                    # P1-01：该块已精确存在于当前目标态，单独跳过，绝不放弃同文件其余待合入差异块的模拟！
                    saw_already_present = True
                    continue
                if m.status == 'exact_match_ready' and m.match_lines:
                    start0 = m.match_lines[0] - 1
                    pre_len = len(hunk_pre_lines(hunk))
                    post_seq = hunk_post_lines(hunk)
                    if (
                        self._encodings.get(rel) == 'utf-8-sig'
                        and start0 == 0
                        and hunk.new_start == 1
                        and post_seq
                        and post_seq[0].startswith('\ufeff')
                    ):
                        post_seq = (post_seq[0][1:], *post_seq[1:])
                    planned.append((
                        start0,
                        start0 + pre_len,
                        post_seq,
                        hunk.new_no_newline,
                        (start0 + pre_len) == len(lines),
                        hunk.hunk_id,
                    ))
                else:
                    # 其余不可确定状态（context_mismatch / ambiguous / target_file_missing / file_too_large 等）不模拟、保持待核实拦截
                    saw_unapplicable = True

            if not planned:
                if saw_already_present and not saw_unapplicable:
                    self._modified_files.add(rel)
                continue
            planned.sort(key=lambda item: (item[0], item[1]))
            # 识别所有彼此重叠的冲突计划块并明确返回给上层阻断，绝不静默跳过
            overlap_indices: set[int] = set()
            max_end = planned[0][1]
            max_end_idx = 0
            for idx in range(1, len(planned)):
                if planned[idx][0] < max_end:
                    overlap_indices.add(max_end_idx)
                    overlap_indices.add(idx)
                if planned[idx][1] > max_end:
                    max_end = planned[idx][1]
                    max_end_idx = idx
            for idx in overlap_indices:
                hid = planned[idx][5]
                overlapping_skipped[hid] = (
                    f'差异块 `{hid}` 映射到目标文件 `{rel}` 的行区间 [{planned[idx][0] + 1}, {planned[idx][1]}] '
                    '与同文件另一已批准差异块存在重叠，暂停模拟并交人工核实。'
                )
            safe_planned = [item for idx, item in enumerate(planned) if idx not in overlap_indices]
            if not safe_planned:
                continue

            new_has_nl = has_nl
            for start0, end0, post_seq, post_no_nl, reached_eof, _hid in reversed(safe_planned):
                lines[start0:end0] = list(post_seq)
                if reached_eof and (post_no_nl or not has_nl):
                    new_has_nl = not post_no_nl
            self._state[rel] = ('ok', lines, new_has_nl)
            self._modified_files.add(rel)
        return overlapping_skipped

    def get_simulated_text(self, rel_path: str) -> str | None:
        rel = str(rel_path or '').replace('\\', '/').lstrip('/')
        if rel not in self._state:
            return None
        kind, payload, has_nl = self._state[rel]
        if kind != 'ok' or not isinstance(payload, list):
            return None
        return '\n'.join(payload) + ('\n' if has_nl else '')

    def export_simulated_texts(self) -> dict[str, str]:
        """导出全部已模拟文件的最终文本（只读副本，含已模拟删除文件的空串标记，用于依赖分析确认调用与继承状态）。"""
        out: dict[str, str] = {}
        for rel in self._modified_files:
            state_entry = self._state.get(rel)
            if state_entry is not None and state_entry[0] == 'missing':
                out[rel] = ''
                continue
            txt = self.get_simulated_text(rel)
            if txt is not None:
                out[rel] = txt
        return out


def _parse_yaml_kv_map(text: str) -> tuple[dict[str, str], list[tuple[int, str]]]:
    """轻量解析 YAML 文件中的层级 `full.dotted.key -> value` 映射以及每行结束时的父栈。"""
    kv: dict[str, str] = {}
    stack: list[tuple[int, str]] = []
    line_stacks: list[tuple[int, str]] = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith('#') or s.startswith('- ') or ':' not in s:
            continue
        indent = len(raw) - len(raw.lstrip(' '))
        key_part, val_part = s.split(':', 1)
        key_clean = key_part.strip().strip('"\'')
        if not key_clean or ' ' in key_clean:
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key_clean))
        val_clean = val_part.split(' #', 1)[0].strip()
        if val_clean and val_clean not in ('|', '>', '|-', '>-', '{', '['):
            full_key = '.'.join(k for _i, k in stack)
            kv[full_key] = val_clean
    line_stacks = list(stack)
    return kv, line_stacks


def _parse_properties_kv_map(text: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith(('#', '!')):
            continue
        if s.startswith('export '):
            s = s[len('export '):].strip()
        m = re.match(r'^([A-Za-z0-9_.\-/]+)\s*[:=]\s*(.*)$', s)
        if m:
            kv[m.group(1).strip()] = m.group(2).strip()
    return kv


def _read_target_config_text(
    target_wc_path: str,
    rel_path: str,
    *,
    max_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES,
) -> tuple[bool, str | None]:
    """只读加载目标工作副本配置文件文本。返回 `(exists, text_or_none)`。"""
    if not target_wc_path or not rel_path:
        return False, None
    wc_abs = os.path.abspath(target_wc_path)
    abs_p = os.path.normpath(os.path.join(wc_abs, rel_path.replace('\\', '/').lstrip('/')))
    try:
        if os.path.commonpath([wc_abs, os.path.abspath(abs_p)]) != wc_abs:
            return False, None
    except ValueError:
        return False, None
    if not os.path.isfile(abs_p):
        return False, None
    try:
        with open(abs_p, 'rb') as stream:
            raw = stream.read(max_file_bytes + 1)
    except OSError:
        return True, None
    if len(raw) > max_file_bytes:
        return True, None
    decoded = decode_text_bytes(raw, filename=rel_path, max_size=max_file_bytes)
    if not decoded.get('ok'):
        return True, None
    return True, decoded['text']


def _yaml_document_has_duplicate_keys(text: str) -> tuple[bool, bool]:
    """检查完整 YAML 文档是否存在重复键（含同级重复容器键或重复叶子键）。返回 `(has_dup, parse_reliable)`。"""
    stack: list[tuple[int, str]] = []
    seen_sibling_keys: set[tuple[tuple[str, ...], str]] = set()
    seen_leaf_keys: set[str] = set()
    in_block_scalar_indent: int | None = None

    for raw in text.splitlines():
        if '\t' in raw[: len(raw) - len(raw.lstrip())]:
            return False, False
        s = raw.strip()
        if not s or s.startswith('#'):
            continue
        indent = len(raw) - len(raw.lstrip(' '))
        if in_block_scalar_indent is not None:
            if indent > in_block_scalar_indent:
                continue
            in_block_scalar_indent = None
        if s == '---' or s == '...':
            # 多文档 YAML：按文档重置作用域（复杂多文档按不可自动判定处理更安全）
            return False, False
        if s.startswith('- '):
            # 列表项内复杂嵌套结构不强行假设扁平唯一键
            continue
        if ':' not in s:
            continue
        key_part, val_part = s.split(':', 1)
        key_clean = key_part.strip().strip('"\'')
        if not key_clean or ' ' in key_clean:
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent_path = tuple(k for _i, k in stack)
        sibling_key = (parent_path, key_clean)
        if sibling_key in seen_sibling_keys:
            return True, True
        seen_sibling_keys.add(sibling_key)
        stack.append((indent, key_clean))
        val_clean = val_part.split(' #', 1)[0].strip()
        if val_clean in ('|', '>', '|-', '>-'):
            in_block_scalar_indent = indent
            continue
        if val_clean and val_clean not in ('{', '['):
            full_key = '.'.join(k for _i, k in stack)
            if full_key in seen_leaf_keys:
                return True, True
            seen_leaf_keys.add(full_key)
    return False, True


def _properties_document_has_duplicate_keys(text: str) -> bool:
    seen: set[str] = set()
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith(('#', '!')):
            continue
        if s.startswith('export '):
            s = s[len('export '):].strip()
        m = re.match(r'^([A-Za-z0-9_.\-/]+)\s*[:=]\s*(.*)$', s)
        if m:
            k = m.group(1).strip()
            if k in seen:
                return True
            seen.add(k)
    return False


def _simulate_config_hunk_and_check_duplicates(
    hunk: RawDiffHunk,
    target_text: str,
    ext: str,
) -> str:
    """对模拟合入后的完整配置文件做重复键检查。返回 `'ok' | 'duplicate_key' | 'uncertain'`。"""
    t_lines = _split_lines_exact(target_text)
    pre = hunk_pre_lines(hunk)
    post = hunk_post_lines(hunk)
    matches = _find_exact_subsequence_lines(t_lines, pre) if pre else ()
    if len(matches) != 1:
        return 'uncertain'
    start0 = matches[0] - 1
    merged_lines = [*t_lines[:start0], *post, *t_lines[start0 + len(pre):]]
    merged_text = '\n'.join(merged_lines)
    if ext in ('.yml', '.yaml'):
        has_dup, reliable = _yaml_document_has_duplicate_keys(merged_text)
        if not reliable:
            return 'uncertain'
        return 'duplicate_key' if has_dup else 'ok'
    return 'duplicate_key' if _properties_document_has_duplicate_keys(merged_text) else 'ok'


def _resolve_yaml_hunk_added_kv(
    hunk: RawDiffHunk,
    target_text: str | None,
) -> tuple[dict[str, str], bool, bool]:
    """按完整有序上下文（目标前文 + 差异块全部行含中间未变父节点）解析 YAML 新增键。

    返回 `(added_kv, reliable, has_internal_duplicate)`。
    """
    prefix_lines: list[str] = []
    has_exact_prefix = False
    if target_text is not None:
        t_lines = _split_lines_exact(target_text)
        pre = hunk_pre_lines(hunk)
        matches = _find_exact_subsequence_lines(t_lines, pre) if pre else ()
        if len(matches) == 1:
            prefix_lines = t_lines[: matches[0] - 1]
            has_exact_prefix = True

    stack: list[tuple[int, str]] = []
    for raw in prefix_lines:
        if '\t' in raw[: len(raw) - len(raw.lstrip())]:
            return {}, False, False
        s = raw.strip()
        if not s or s.startswith('#') or s.startswith('- ') or ':' not in s:
            continue
        indent = len(raw) - len(raw.lstrip(' '))
        key_clean = s.split(':', 1)[0].strip().strip('"\'')
        if not key_clean or ' ' in key_clean:
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key_clean))

    added_kv: dict[str, str] = {}
    has_internal_dup = False
    seen_root_in_hunk = False

    # P1-03：按原始差异块完整顺序遍历（含两个 `+` 区域之间的未变父级上下文行！）
    for raw_diff_line in hunk.raw_lines:
        if not raw_diff_line:
            continue
        tag = raw_diff_line[0]
        if tag == '-':
            continue
        body = raw_diff_line[1:] if tag in (' ', '+') else raw_diff_line
        if '\t' in body[: len(body) - len(body.lstrip())]:
            return {}, False, False
        s = body.strip()
        if not s or s.startswith('#'):
            continue

        if tag == ' ':
            if s.startswith('- ') or ':' not in s:
                continue
            indent = len(body) - len(body.lstrip(' '))
            key_clean = s.split(':', 1)[0].strip().strip('"\'')
            if not key_clean or ' ' in key_clean:
                continue
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, key_clean))
            if indent == 0:
                seen_root_in_hunk = True
            continue

        if tag == '+':
            if s.startswith('- ') or ':' not in s:
                return {}, False, False
            indent = len(body) - len(body.lstrip(' '))
            key_part, val_part = s.split(':', 1)
            key_clean = key_part.strip().strip('"\'')
            if not key_clean or ' ' in key_clean:
                return {}, False, False
            if indent > 0:
                if not any(st_indent < indent for st_indent, _ in stack):
                    return {}, False, False
                if not has_exact_prefix and not seen_root_in_hunk and not any(st_indent == 0 for st_indent, _ in stack):
                    return {}, False, False
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, key_clean))
            if indent == 0:
                seen_root_in_hunk = True
            val_clean = val_part.split(' #', 1)[0].strip()
            if val_clean in ('|', '>', '|-', '>-'):
                return {}, False, False
            if val_clean:
                full_key = '.'.join(k for _i, k in stack)
                if full_key in added_kv:
                    has_internal_dup = True
                added_kv[full_key] = val_clean
    return added_kv, bool(added_kv), has_internal_dup


def classify_config_hunk(
    hunk: RawDiffHunk,
    *,
    target_wc_path: str = '',
    target_text_override: str | None = None,
    target_exists_override: bool | None = None,
) -> str:
    """区分配置文件差异块的真实变更类型，并核对当前目标态（含多版本累计模拟态）同名配置键与重复键。

    返回：
    - `'add_only'`：仅新增配置项、层级可可靠确认、当前目标态尚不存在同名键且模拟合入无重复键；
    - `'already_exists_same'`：新增配置键全部已存在于目标文件且值完全一致；
    - `'mixed_existing_and_add'`：同一差异块同时混合目标已有同值键与真正新增键（整块合入会造成重复键，禁止纯新增）；
    - `'target_key_conflict'`：源 Diff 看似纯新增，但目标文件已存在同名配置键且值不同，或模拟合入产生重复键；
    - `'scope_uncertain'`：无法可靠确认配置层级/作用域、无法精确模拟或目标不可读（暂停自动判断）；
    - `'mixed_env_and_add'`：同一差异块同时包含删除/改写已有行与额外新增项（不可安全拆分）；
    - `'modify_or_delete'`：仅修改或删除已有配置行。
    """
    sig_removed = [line for line in hunk.removed_lines if line.strip() and not line.strip().startswith(('#', '!', '//'))]
    sig_added = [line for line in hunk.added_lines if line.strip() and not line.strip().startswith(('#', '!', '//'))]

    if sig_removed and sig_added:
        def _extract_key(raw_line: str) -> str:
            s = raw_line.strip()
            for sep in ('=', ':'):
                if sep in s:
                    return s.split(sep, 1)[0].strip().strip('"\'')
            return s

        rem_keys = {_extract_key(line) for line in sig_removed}
        add_keys = {_extract_key(line) for line in sig_added}
        if add_keys - rem_keys:
            return 'mixed_env_and_add'
        return 'modify_or_delete'

    if not sig_added or sig_removed:
        return 'modify_or_delete'

    # 源 Diff 仅含新增行 -> 进一步核对目标（含前序批准版本累计模拟态）中的已有配置键与重复键！
    if target_exists_override is not None:
        target_exists = target_exists_override
        target_text = target_text_override
    else:
        if not target_wc_path:
            return 'add_only'
        target_exists, target_text = _read_target_config_text(target_wc_path, hunk.relative_path)

    if target_exists and target_text is None:
        return 'scope_uncertain'
    if not target_exists:
        return 'add_only'

    ext = os.path.splitext(hunk.relative_path)[1].lower()
    if ext in ('.yml', '.yaml'):
        target_kv, _ = _parse_yaml_kv_map(target_text or '')
        added_kv, reliable, has_internal_dup = _resolve_yaml_hunk_added_kv(hunk, target_text)
        if not reliable:
            return 'scope_uncertain'
        if has_internal_dup:
            return 'target_key_conflict'
    elif ext in ('.properties', '.env', '.ini', '.conf') or os.path.basename(hunk.relative_path).lower().startswith('.env'):
        target_kv = _parse_properties_kv_map(target_text or '')
        added_kv = _parse_properties_kv_map('\n'.join(hunk.added_lines))
        if not added_kv:
            return 'scope_uncertain'
        if _properties_document_has_duplicate_keys('\n'.join(hunk.added_lines)):
            return 'target_key_conflict'
    else:
        # XML / JSON 等复杂层级配置无法仅靠行新增安全确认是否同名冲突
        return 'scope_uncertain'

    has_conflict = False
    has_same_existing = False
    has_truly_new = False
    for k, v in added_kv.items():
        if k in target_kv:
            if target_kv[k] != v:
                has_conflict = True
            else:
                has_same_existing = True
        else:
            has_truly_new = True

    if has_conflict:
        return 'target_key_conflict'
    if has_same_existing and has_truly_new:
        return 'mixed_existing_and_add'
    if has_same_existing and not has_truly_new:
        return 'already_exists_same'

    # 最终模拟合入完整配置并检查重复键（防止重复同级父块或上下文漂移）
    sim_dup = _simulate_config_hunk_and_check_duplicates(hunk, target_text or '', ext)
    if sim_dup == 'duplicate_key':
        return 'target_key_conflict'
    if sim_dup != 'ok':
        return 'scope_uncertain'
    return 'add_only'


def build_config_triage_items(
    patches: tuple[DiffFilePatch, ...],
    *,
    target_wc_path: str = '',
    virtual_wc: ReadOnlyVirtualTargetFiles | None = None,
) -> tuple[ConfigTriageItem, ...]:
    """为配置文件改动生成结构化脱敏后的预检裁决条目（结合多版本累计模拟态与流式目标快照指纹）。"""
    items: list[ConfigTriageItem] = []
    for patch in patches:
        if not patch.is_config_file:
            continue
        redacted_chunks: list[str] = []
        hunk_kinds: list[tuple[str, str]] = []
        hunk_previews: list[tuple[str, str]] = []
        total_redacted = 0

        use_virtual = virtual_wc is not None and virtual_wc.has_been_simulated(patch.relative_path)
        sim_override = virtual_wc.get_simulated_text(patch.relative_path) if use_virtual else None
        for hunk in patch.hunks:
            if use_virtual:
                kind = classify_config_hunk(
                    hunk,
                    target_wc_path=target_wc_path,
                    target_text_override=sim_override,
                    target_exists_override=(sim_override is not None),
                )
            else:
                kind = classify_config_hunk(hunk, target_wc_path=target_wc_path)
            hunk_kinds.append((hunk.hunk_id, kind))
            res = redact_config_diff_lines(hunk.raw_lines, relative_path=patch.relative_path)
            hunk_preview = f'{hunk.header}\n{res.text}'
            hunk_previews.append((hunk.hunk_id, hunk_preview))
            redacted_chunks.append(hunk_preview)
            total_redacted += res.redacted_count
        if not redacted_chunks:
            redacted_preview = '（仅属性或二进制变更）'
        else:
            redacted_preview = '\n'.join(redacted_chunks)

        target_sha = (
            compute_target_file_snapshot_sha256(target_wc_path, patch.relative_path)
            if target_wc_path
            else ''
        )
        src_hasher = hashlib.sha256()
        src_hasher.update(f'{patch.revision}\0{patch.relative_path}\0'.encode('utf-8'))
        for h in patch.hunks:
            src_hasher.update(h.fingerprint.encode('utf-8'))
        source_diff_sha = src_hasher.hexdigest()[:24]

        add_only_cnt = sum(1 for _hid, k in hunk_kinds if k == 'add_only')
        mod_cnt = len(hunk_kinds) - add_only_cnt
        items.append(ConfigTriageItem(
            item_id=f'cfg:r{patch.revision}:{patch.relative_path}',
            revision=patch.revision,
            relative_path=patch.relative_path,
            hunk_ids=tuple(h.hunk_id for h in patch.hunks),
            redacted_diff_preview=redacted_preview,
            redacted_secret_count=total_redacted,
            decision_required=True,
            summary=(
                f'r{patch.revision} 修改配置文件 {patch.relative_path}（{len(patch.hunks)} 个差异块：'
                f'纯新增 {add_only_cnt} / 修改或混合 {mod_cnt}'
                + (f'，已脱敏 {total_redacted} 处环境/敏感值' if total_redacted else '')
                + '），须明确选择裁决方式（保留目标/合入指定新增项/确认整体合入/暂缓处理）。'
            ),
            target_snapshot_sha256=target_sha,
            source_diff_sha256=source_diff_sha,
            hunk_kinds=tuple(hunk_kinds),
            hunk_previews=tuple(hunk_previews),
        ))
    return tuple(items)


def validate_cumulative_config_files(
    *,
    virtual_wc: ReadOnlyVirtualTargetFiles,
    config_items: list[ConfigTriageItem],
    approved_hunks_by_rev: dict[int, set[str]],
) -> list[ValidationIssue]:
    """P1-03：全部选中版本按序模拟完毕后，对最终累计生成的完整配置文件执行重复键与层级结构终检。"""
    issues: list[ValidationIssue] = []
    checked_paths: set[str] = set()
    for cfg in config_items:
        rel = cfg.relative_path.replace('\\', '/').lstrip('/')
        if not rel or rel in checked_paths:
            continue
        # 仅当该配置文件至少有一个已批准差异块参与合入时才需检查累计结果
        rev_approved = approved_hunks_by_rev.get(cfg.revision, set())
        if not any(hid in rev_approved for hid in cfg.hunk_ids):
            continue
        checked_paths.add(rel)
        if not virtual_wc.has_been_simulated(rel):
            continue
        final_text = virtual_wc.get_simulated_text(rel)
        if final_text is None:
            continue
        ext = os.path.splitext(rel)[1].lower()
        base_low = os.path.basename(rel).lower()
        if ext in ('.yml', '.yaml'):
            has_dup, reliable = _yaml_document_has_duplicate_keys(final_text)
            if not reliable:
                issues.append(ValidationIssue(
                    code='CONFIG_CUMULATIVE_STRUCTURE_UNCERTAIN',
                    severity='block',
                    message=f'多版本累计模拟后，配置文件 `{rel}` 的 YAML 层级结构无法可靠校验，请人工核实处理。',
                    detail=rel,
                ))
            elif has_dup:
                issues.append(ValidationIssue(
                    code='CONFIG_CUMULATIVE_DUPLICATE_KEY',
                    severity='block',
                    message=f'多版本累计模拟后，配置文件 `{rel}` 出现重复配置键或重复同级配置块，已拦截（防止覆盖或运行异常）。',
                    detail=rel,
                ))
        elif ext in ('.properties', '.env', '.ini', '.conf') or base_low.startswith('.env'):
            if _properties_document_has_duplicate_keys(final_text):
                issues.append(ValidationIssue(
                    code='CONFIG_CUMULATIVE_DUPLICATE_KEY',
                    severity='block',
                    message=f'多版本累计模拟后，配置文件 `{rel}` 出现重复配置键，已拦截（防止运行期配置错乱）。',
                    detail=rel,
                ))
    return issues


def assess_revision_split(
    *,
    revision: int,
    patches: tuple[DiffFilePatch, ...],
    target_wc_path: str,
    excluded_hunk_ids: set[str] | frozenset[str] = frozenset(),
    log_entry: SvnLogEntry | None = None,
    source_rel_path: str = '',
    virtual_wc: ReadOnlyVirtualTargetFiles | None = None,
    max_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES,
) -> RevisionSplitAssessment:
    """评估单个修订的原始差异块精确匹配度、重叠冲突、部分合入约束与不可分离风险。

    当传入 `virtual_wc` 时，严格基于前序已批准版本顺序模拟后的目标状态进行匹配，保证拆分校验、
    历史核查与页面展示使用完全一致的顺序结论。
    """
    all_hunks: list[RawDiffHunk] = []
    for patch in patches:
        all_hunks.extend(patch.hunks)

    if virtual_wc is not None:
        hunk_matches: list[HunkTargetMatch] = [
            virtual_wc.assess_hunk_match(hunk)
            for hunk in all_hunks
        ]
    else:
        hunk_matches = [
            assess_hunk_against_target(hunk, target_wc_path, max_file_bytes=max_file_bytes)
            for hunk in all_hunks
        ]
    match_by_id = {m.hunk_id: m for m in hunk_matches}

    all_ids = [h.hunk_id for h in all_hunks]
    excluded = tuple(hid for hid in all_ids if hid in excluded_hunk_ids)
    approved = tuple(hid for hid in all_ids if hid not in excluded_hunk_ids)
    approved_set = set(approved)
    is_partial = len(excluded) > 0

    inseparable_reasons: list[str] = []
    # 解析完整性错误一律阻塞（无论整版还是部分合入）
    inseparable_reasons.extend(
        validate_patches_against_log_entry(
            patches,
            log_entry=log_entry,
            source_rel_path=source_rel_path,
        )
    )

    # P1-02：检测同文件内多个已批准差异块在当前目标态上的行区间重叠冲突，明确升级为 overlapping_hunks 并阻断
    hunk_by_id = {h.hunk_id: h for h in all_hunks}
    intervals_by_file: dict[str, list[tuple[int, int, str]]] = {}
    for hid in approved:
        m = match_by_id.get(hid)
        h = hunk_by_id.get(hid)
        if m is not None and h is not None and m.status == 'exact_match_ready' and m.match_lines:
            if not (h.old_start == 0 and h.old_count == 0) and not (h.new_start == 0 and h.new_count == 0):
                start0 = m.match_lines[0] - 1
                end0 = start0 + len(hunk_pre_lines(h))
                intervals_by_file.setdefault(m.relative_path, []).append((start0, end0, hid))

    overlapping_reasons: dict[str, str] = {}
    for rel_f, ivs in intervals_by_file.items():
        if len(ivs) < 2:
            continue
        ivs.sort(key=lambda item: (item[0], item[1]))
        ov_idx: set[int] = set()
        max_end = ivs[0][1]
        max_end_i = 0
        for idx in range(1, len(ivs)):
            if ivs[idx][0] < max_end:
                ov_idx.add(max_end_i)
                ov_idx.add(idx)
            if ivs[idx][1] > max_end:
                max_end = ivs[idx][1]
                max_end_i = idx
        for idx in ov_idx:
            s0, e0, hid = ivs[idx]
            overlapping_reasons[hid] = (
                f'已批准差异块 `{hid}` 映射到 `{rel_f}` 第 {s0 + 1}–{e0} 行，与同文件另一已批准差异块重叠（overlapping_hunks），暂停模拟并交人工核实。'
            )

    if overlapping_reasons:
        updated_matches: list[HunkTargetMatch] = []
        for m in hunk_matches:
            ov_msg = overlapping_reasons.get(m.hunk_id)
            if ov_msg is not None:
                updated_matches.append(HunkTargetMatch(
                    hunk_id=m.hunk_id,
                    revision=m.revision,
                    relative_path=m.relative_path,
                    status='overlapping_hunks',
                    match_lines=m.match_lines,
                    reason=ov_msg,
                    can_apply_exact=False,
                ))
            else:
                updated_matches.append(m)
        hunk_matches = updated_matches
        match_by_id = {m.hunk_id: m for m in hunk_matches}
        for hid in approved:
            if hid in overlapping_reasons:
                inseparable_reasons.append(overlapping_reasons[hid])

    # 选中修改的超限大文件（超出精确匹配与模拟上限）无论整版或部分合入均明确暂停交人工处理
    for hid in approved:
        m = match_by_id.get(hid)
        if m is not None and m.status == 'file_too_large':
            inseparable_reasons.append(f'已批准差异块 `{hid}` 所在目标文件超限（file_too_large）：{m.reason}')

    if is_partial:
        # 部分合入禁止改写代码或模糊匹配，且涉及不可分离的属性/树操作时必须暂停
        for patch in patches:
            if patch.has_property_changes:
                inseparable_reasons.append(
                    f'r{revision} 在 `{patch.relative_path or "<根目录>"}` 包含 SVN 属性变更（{", ".join(patch.property_names) or "属性"}），部分合入无法安全分离，须暂停人工核实。'
                )
            if patch.is_binary:
                inseparable_reasons.append(
                    f'r{revision} 包含二进制文件 `{patch.relative_path}`，无法按原始文本差异块拆分。'
                )
        if log_entry is not None:
            for cp in log_entry.changed_paths:
                if cp.action in ('D', 'R') or cp.copyfrom_path:
                    inseparable_reasons.append(
                        f'r{revision} 包含目录树操作（{cp.action} {cp.path}），部分合入时须暂停人工核实。'
                    )
        for hid in approved:
            m = match_by_id.get(hid)
            if m is None:
                continue
            if m.status in ('ambiguous_duplicate_context', 'context_mismatch', 'target_file_missing', 'binary_or_unreadable'):
                inseparable_reasons.append(
                    f'已批准差异块 `{hid}` 无法精确匹配目标文件（{m.status}）：{m.reason}'
                )

    config_items = build_config_triage_items(
        patches,
        target_wc_path=target_wc_path,
        virtual_wc=virtual_wc,
    )
    return RevisionSplitAssessment(
        revision=int(revision),
        files=patches,
        hunk_matches=tuple(hunk_matches),
        is_partial=is_partial,
        approved_hunk_ids=approved,
        excluded_hunk_ids=excluded,
        inseparable_reasons=tuple(inseparable_reasons),
        config_items=config_items,
    )
