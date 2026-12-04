# -*- coding: utf-8 -*-
"""Workbench artifact delivery verifiers (HTML document shell & SPA mount check)."""

from __future__ import annotations

import os
import re
from html.parser import HTMLParser

from .tools_fs import _read_complete_file_impl

_SCRIPT_LINE_COMMENT_RE = re.compile(r'//[^\n]*')
_SCRIPT_BLOCK_COMMENT_RE = re.compile(r'/\*[\s\S]*?\*/')
_SCRIPT_RENDER_RE = re.compile(
    r'\b(?:document\.|getElementById|querySelector|createElement|innerHTML|outerHTML|'
    r'textContent|appendChild|insertAdjacentHTML|mount|render|createApp|ReactDOM|echarts|Chart)\b',
    re.I,
)


class _HtmlDocumentCheck(HTMLParser):
    """Check the document shell and substantive static/SPA body without executing it."""

    _MOUNT_TAGS = frozenset({'div', 'main', 'section', 'article', 'app-root', 'canvas', 'svg'})
    _VISUAL_TAGS = frozenset({'img', 'svg', 'canvas', 'iframe', 'table', 'form'})

    def __init__(self):
        super().__init__()
        self.shell = []
        self.in_body = False
        self.has_static_content = False
        self.has_mount_container = False
        self.has_script_render = False
        self._script_parts = []
        self.ignored = ''

    @property
    def has_content(self) -> bool:
        return self.has_static_content or (self.has_mount_container and self.has_script_render)

    def handle_starttag(self, tag, attrs):
        low = tag.lower()
        if low in {'html', 'body'}:
            self.shell.append(low)
        if low == 'body':
            self.in_body = True
        if low in {'style', 'script'}:
            self.ignored = low
        if self.in_body and low in self._VISUAL_TAGS:
            self.has_static_content = True
        if self.in_body and low in self._MOUNT_TAGS:
            attr_map = {str(k or '').lower(): str(v or '').strip() for k, v in (attrs or ())}
            if attr_map.get('id') or attr_map.get('class'):
                self.has_mount_container = True

    def handle_endtag(self, tag):
        low = tag.lower()
        if low in {'html', 'body'}:
            self.shell.append('/' + low)
        if low == 'body':
            self.in_body = False
        if low == 'script' and self._script_parts:
            raw_js = ''.join(self._script_parts)
            self._script_parts.clear()
            stripped_js = _SCRIPT_BLOCK_COMMENT_RE.sub('', raw_js)
            stripped_js = _SCRIPT_LINE_COMMENT_RE.sub('', stripped_js)
            if _SCRIPT_RENDER_RE.search(stripped_js):
                self.has_script_render = True
        if low == self.ignored:
            self.ignored = ''

    def handle_data(self, data):
        if self.ignored == 'script':
            self._script_parts.append(data)
        elif self.in_body and not self.ignored and data.strip():
            self.has_static_content = True


REGISTERED_VERIFIERS = frozenset({'html_document_v2'})


def _skill_uses_html_verifier(skill_snapshot) -> bool:
    if skill_snapshot is None:
        return False
    return (
        getattr(skill_snapshot, 'verifier_id', None) == 'html_document_v2'
        or getattr(skill_snapshot, 'id', None) == 'business_flow_html'
    )


def _html_delivery_request(question, messages, skill_snapshot):
    """Return explicit output paths (possibly unnamed), or None for conversation."""
    candidates = [question, *(m.get('content') for m in reversed(messages) if m.get('role') == 'user')]
    for candidate in candidates:
        prompt = re.split(r'\n\n(?:以下是|The following are|Attached workspace images|<workspace_reference_context>|<project_reference_context>)', str(candidate or ''), maxsplit=1)[0].strip()
        if prompt and not re.fullmatch(r'(?:请)?(?:继续|接着做|continue)[吧。.!！\s]*', prompt, re.I):
            break
    else:
        return None
    if re.search(r'(?:不要|不用|无需)(?:生成|创建|写|修改|保存|落盘)|先别|只(?:讲|解释|分析|贴代码|给代码)|'
                 r'\b(?:do not|don.t)\s+(?:write|create|generate|edit)\b', prompt, re.I):
        return None
    create = re.search(r'生成|制作|创建|导出|输出|写入|保存|落盘|修改|更新|补全|完善|做(?:成|个|一个)|写(?:个|一个)|'
                       r'\b(?:generate|create|write|save|update|edit|finish|build|make|export)\b', prompt, re.I)
    html = re.search(r'html?\b|网页', prompt, re.I | re.ASCII)
    uses_html_verifier = _skill_uses_html_verifier(skill_snapshot)
    skill_flow = uses_html_verifier and re.search(r'流程图?|flowchart|页面|报告|架构图', prompt, re.I)
    if not create or not (html or skill_flow):
        return None
    if not uses_html_verifier:
        example = re.search(r'示例|片段|样例|直接发(?:在)?这里|发在这里|\b(?:demo|snippet|example)\b', prompt, re.I)
        file_intent = re.search(r'\.html?\b|落盘|保存|导出|写入|(?:生成|创建).{0,20}文件|'
                                r'\b(?:save|export|to (?:a )?file|on disk)\b', prompt, re.I | re.ASCII)
        if example and not file_intent:
            return None
    if re.search(r'如何|怎么|解释|说明|为什么|\b(?:how|why|explain)\b', prompt[:create.start()], re.I):
        return None
    clause = prompt[create.end():].strip()
    if not clause or (create.group() in {'修改', '更新', '完善', '补全'} and '.htm' not in clause.lower()):
        clause = prompt[:create.start()]
    paths = re.findall(r'[\x60"“]([^\x60"”\n]+?\.html?)[\x60"”]|(?:^|\s|[：:、，])([\w./\\-]+\.html?)', clause, re.I)
    return tuple(dict.fromkeys(quoted or bare for quoted, bare in paths))


def _check_html_delivery(workspace, targets, results):
    receipts = {}
    expected = {os.path.normcase(os.path.normpath(path)): path for path in targets}
    for result in results:
        if not result.ok or not result.limits.get('file_change_committed') or not isinstance(result.data, dict):
            continue
        data = result.data
        path = data.get('path')
        if not isinstance(path, str) or not path.lower().endswith(('.html', '.htm')):
            continue
        key = os.path.normcase(os.path.normpath(path))
        if expected and key not in expected:
            continue
        receipts[key] = (path, data.get('after_sha256'))
    missing = [path for key, path in expected.items() if key not in receipts]
    if missing or not receipts:
        return False, '本轮尚无相应文件的成功写入回执，HTML 尚未交付：' + '、'.join(missing or ['未生成文件']) + '。'
    for path, digest in receipts.values():
        read = _read_complete_file_impl(path, workspace)
        if not digest or not read.get('ok') or read.get('sha256') != digest:
            return False, f'HTML 尚未交付：{path}。文件已变化、已删除或无法核对，请先读取当前文件。'
        doc = _HtmlDocumentCheck()
        try:
            doc.feed(read['content'])
            doc.close()
        except (ValueError, AssertionError):
            return False, f'HTML 已写入 {path}，文档结构无法解析。'
        if doc.shell != ['html', 'body', '/body', '/html'] or not doc.has_content:
            return False, f'HTML 已部分写入 {path}，请检查正文及 body、html 的起止标签。'
    return True, '已完成离线 HTML 结构核对（未执行 JS 运行态渲染）：' + '、'.join(path for path, _ in receipts.values())
