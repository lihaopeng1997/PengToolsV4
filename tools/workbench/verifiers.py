# -*- coding: utf-8 -*-
"""Verify workbench completion claims against this run and the bound workspace."""

from __future__ import annotations

import os
import re
from html.parser import HTMLParser

from .change_review import review_key
from .sandbox import (
    WHITELIST_EXTENSIONS, _WORKSPACE_FILE_CHANGES, _file_fingerprint,
    _is_sensitive_credential_file, validate_path,
)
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


_CONTINUE = re.compile(
    r'(?:请)?(?:继续(?:执行|处理|完成)?(?:上次|之前|刚才)?(?:未完成的?)?(?:任务|工作)?|接着做|续做|continue|resume)[吧。.!！\s]*',
    re.I,
)


def _html_delivery_request(question, messages, skill_snapshot):
    """Return explicit output paths (possibly unnamed), or None for conversation."""
    candidates = [question, *(m.get('content') for m in reversed(messages) if m.get('role') == 'user')]
    for candidate in candidates:
        prompt = re.split(r'\n\n(?:以下是|The following are|Attached workspace images|<workspace_reference_context>|<project_reference_context>)', str(candidate or ''), maxsplit=1)[0].strip()
        if prompt and not _CONTINUE.fullmatch(prompt):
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


def _check_html_delivery(workspace, targets, results, *, prior_writes=None):
    expected = {os.path.normcase(os.path.normpath(path)): path for path in targets}
    receipts = {key: (data['path'], data['after_sha256']) for key, data in (prior_writes or {}).items()
                if key.endswith(('.html', '.htm')) and (not expected or key in expected)}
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


# Match affirmative summaries, not a proposed patch, a quotation or a future step.
_CHANGE = r'(?:修复|修好|修改|更新|改好|更改|写入|写好|新建|创建|保存|删除|移除|落盘|生成|重构|优化|应用补丁)'
_CHANGE_CLAIM = re.compile(
    rf'(?:已(?:经)?|成功)(?:完成|成功|直接|将|把|在)?[^，。；\n]{{0,24}}?{_CHANGE}|'
    rf'{_CHANGE}(?:完毕|完成|成功|好了)|已(?:经)?将补丁应用|'
    r'(?:^|\b(?:(?:i|we)(?:[\x27’]ve)?|have|has|was|were|successfully)\s+)(?:fixed|edited|updated|created|deleted|wrote|saved|modified|implemented|refactored)\b',
    re.I,
)
_TEST_PASS = re.compile(
    r'(?:测试|用例|复测|单测|pytest)[^，。；\n]{0,20}(?:通过|全绿|成功|无失败)|'
    r'已通过\s*(?:\d{1,8}\s*(?:项|个|条)?)?(?:测试|用例|复测|单测)|'
    r'\d{1,8}\s*(?:项|个|条)?\s*(?:全部|均)?通过|(?:全(?:部|量)|所有)(?:已)?通过|'
    r'\b(?:tests?|pytest|suite)\b.{0,24}\b(?:pass(?:ed|ing)?|green|succeeded)\b|\b\d+\s+passed\b', re.I,
)
_TEST_RAN = re.compile(
    r'已(?:经)?(?:执行|运行|跑过|跑了|完成)(?:了)?\s*(?:单元)?(?:测试|用例|pytest)|\b(?:ran|executed)\s+(?:the )?(?:tests?|pytest)\b', re.I,
)
_DONE = re.compile(
    r'^(?:任务|工作|本轮|本次|我)?(?:全部|都|均)?(?:已(?:经)?|现已)?(?:成功|处理|操作)?(?:完成|搞定)(?:了|啦)?[！!。.\s]*$|'
    r'^(?:all done|done|task completed)[.! ]*$', re.I,
)
_TEST_REQUEST = re.compile(r'(?:运行|执行|跑|做|通过)(?:一下|下|全部|所有|单元|\s)*(?:测试|用例|pytest)|复测|回归测试|\b(?:run|pass) (?:the )?(?:tests?|pytest)\b', re.I)
_CHANGE_REQUEST = re.compile(rf'{_CHANGE}|\b(?:fix|edit|modify|create|update|write|delete|refactor)\b', re.I)
_NON_ACTION = re.compile(r'不要|无需|不用|暂不|先别|只(?:需|要)?(?:分析|解释|讲|看|给|提供)|如何|怎么|为什么|\b(?:explain|how to|do not|don.t|without)\b', re.I)
_REFERENCE = re.compile(
    r'示例|假设|如果|建议|可以|将会|下一步|是否|[?？]|^(?:之前|上次|此前|历史|请|当(?!前))|'
    r'不是|并非|不代表|不表示|不能声称|不会声称|不一定|'
    r'\b(?:example|if|would|could|should|will|previously)\b', re.I,
)
_QUOTED_PATH = r'[\x60"“]([^\x60"”\r\n]+?\.\w+)[\x60"”]'
_FILE_TOKEN = re.compile(_QUOTED_PATH + r'|(?<![a-zA-Z0-9_./\\-])([a-zA-Z0-9_./\\-]+\.[a-zA-Z0-9]+)')
_COMMAND_PATH = re.compile(_QUOTED_PATH + r'|(?<![\w./\\-])([\w./\\-]+\.[a-zA-Z][a-zA-Z0-9]*)')


def _named_files(clause: str, *, command: bool = False) -> set[str]:
    # Explicit file commands can name Unicode paths and other source extensions.
    # Keep prose completion claims restricted to known types to avoid incidental matches.
    pattern = _COMMAND_PATH if command else _FILE_TOKEN
    paths = set()
    for quoted, bare in pattern.findall(clause):
        path = quoted or bare
        if command or os.path.splitext(path)[1].lower() in WHITELIST_EXTENSIONS | {'.pptx'}:
            paths.add(os.path.normcase(os.path.normpath(path)))
    return paths


def _answer_body(answer):
    body = re.sub(r'^\s*(?:\x60{3}|~{3}).*?(?:\x60{3}|~{3}|\Z)', '', answer, flags=re.M | re.S)
    return re.sub(r'^\s*>[^\n]*', '', body, flags=re.M).replace('**', '')


_ALIGNED = re.compile(
    r'(?:前后端|接口|字段|映射|关联(?:文件|代码|修改|项)|各层|引用|调用方).{0,12}'
    r'(?:均|都|已(?:经)?|全部|完全|保持).{0,5}(?:同步|一致|对齐|匹配)|'
    r'(?:前后端|(?:所有|全部)(?:修改|关联|字段|接口|映射|引用|任务|问题))'
    r'.{0,12}(?:均|都|已(?:经)?|全部).{0,5}(?:完成|修复|处理完|处理好)|'
    r'(?:已(?:经)?|全部|均|都)(?:全部|完全|成功)?(?:同步|对齐)(?:了)?(?:所有|全部)?(?:前后端|接口|字段|映射|关联文件)|'
    r'(?:没有|无|不存在)(?:任何|其他|剩余)?(?:遗漏|漏改|待处理项)|'
    r'^(?:本次|本轮|任务|工作|需求)?(?:已(?:经)?)?(?:全部|全都|均|都)(?:已(?:经)?)?(?:完成|同步|搞定|处理完|修复)|'
    r'\b(?:(?:all |everything is )(?:done|completed?|fixed)|(?:fields?|mappings?|frontend and backend|references?) '
    r'(?:are |have been )?(?:fully |all )?(?:synced|synchronized|aligned|consistent)|nothing (?:left|missing))\b', re.I,
)


def claims_alignment(question, answer):
    """Do not treat a receipt for one edit as a claim about every linked file."""
    body = _answer_body(answer)
    for clause in re.split(r'[。；;，,\n]|(?<=\.)\s+', body):
        clause = clause.strip(' \t-*')
        if _REFERENCE.search(clause) or re.search(
                r'尚未|没有全部|还未|并未|未能|暂未|未完成|未全部|不保证|无法|不能|'
                r'待确认|计划|准备|仍需|尚无证据|不确定|未确认|还没|'
                r'\b(?:not|never|cannot|unable|pending)\b', clause, re.I):
            continue
        if re.search(r'(?:没有|无|不存在)(?:任何|其他|剩余)?(?:未同步|未对齐|不一致)', clause):
            return True
        if re.search(r'未同步|未对齐|不一致|未匹配|没有同步|没有对齐', clause):
            continue
        if _ALIGNED.search(clause):
            return True
    return bool(_DONE.fullmatch(body.strip()) and not _NON_ACTION.search(question)
                and re.search(r'同步|联动|对齐|全部|所有|\b(?:sync|synchronize|align|all)\b', question, re.I))


def acknowledges_uncertain_reference(question: str, answer: str) -> bool:
    """A possible global lookup may rely on runtime injection. Keep the warning visible."""
    body = _answer_body(answer)
    if claims_alignment(question, body) or re.search(
            r'已(?:经)?(?:全部)?(?:修复|解决|完成)|\b(?:fixed|resolved|completed)\b', body, re.I):
        return False
    return bool(re.search(
        r'动态(?:注入|绑定|加载)|运行时注入|可能未定义|(?:变量|引用|名称|导入).{0,22}(?:无法确认|待核对|需人工|不确定)|'
        r'\b(?:dynamic(?:ally)?|unresolved|unverified|uncertain)\b', body, re.I,
    ))


def _completion_claims(question: str, answer: str) -> tuple[bool, set[str], bool, bool]:
    """Only check claims of work done, with a narrow fallback for a bare 'done'."""
    body = _answer_body(answer)
    change = passed = ran = False
    targets = set()
    for clause in re.split(r'[。；;，,\n]|(?<=\.)\s+', body):
        clause = clause.strip(' \t-*')
        if _REFERENCE.search(clause):
            continue
        if _CHANGE_CLAIM.search(clause) and not re.search(
            r'(?:未|没有|无法|不能|尚未|无需|不要|不代表|不表示|并非|未能|还需|计划|准备|尝试)|'
            r'\b(?:not|never|failed to|cannot|unable to)\b', clause, re.I
        ):
            change = True
            # A subsequent test command can name files that were not edited.
            target_clause = re.split(
                r'(?:并|随后|然后|再)\s*(?:已)?(?:运行|执行|测试|复测)|\band (?:ran|tested|executed)\b',
                clause, maxsplit=1, flags=re.I,
            )[0]
            targets.update(_named_files(target_clause))
        if not re.search(r'(?:未|没(?:有)?|不)(?:能|全部|都|完全)?通过|未运行|未执行|未跑|没有运行|无法|尚未|未能|并非|'
                         r'\b(?:not|never|no tests|cannot|unable to)\b', clause, re.I):
            passed |= bool(_TEST_PASS.search(clause))
            ran |= bool(_TEST_RAN.search(clause))
    if _DONE.fullmatch(body.strip()) and not _NON_ACTION.search(question):
        change |= bool(_CHANGE_REQUEST.search(question))
        passed |= bool(_TEST_REQUEST.search(question))
    if change and not targets:
        for part in re.split(r'[，,。；;\n]', question):
            if _CHANGE_REQUEST.search(part) and not _NON_ACTION.search(part):
                files = _named_files(part)
                if len(files) == 1:
                    targets.update(files)
    return change, targets, passed, ran


def _write_problem(workspace, data):
    ok, path, _ = validate_path(data['path'], workspace)
    if not ok or _is_sensitive_credential_file(data['path'], path):
        return '文件路径已失效，无法核实变更。'
    try:
        if data['tool'] == 'delete_file':
            if os.path.lexists(path):
                return '已删除的文件再次出现，请重新核对。'
        else:
            expected = data.get('after_sha256')
            if not expected or _file_fingerprint(path) != (True, expected):
                return '文件已变化、已删除或无法核对，请重新读取。'
    except OSError:
        return '无法读取变更后的文件，请重新核对。'
    return ''


def _completion_problem(workspace, question, answer, results, *, unresolved_tests=False, prior_writes=None):
    """Only host receipts and rechecked local checkpoints can attest success."""
    change, targets, passed, ran = _completion_claims(question, answer)
    if not (change or passed or ran):
        return ''
    writes = dict(prior_writes or {})
    original = {key: data['before_sha256'] for key, data in writes.items()}
    last_write = -1
    last_test = None
    for index, result in enumerate(results):
        data = result.data if isinstance(result.data, dict) else {}
        tool = data.get('tool')
        if tool == 'run_test':
            last_test = (index, result.ok, data.get('returncode'), data.get('output') or '')
        if tool not in _WORKSPACE_FILE_CHANGES or not result.ok or not result.limits.get('file_change_committed'):
            continue
        path = data.get('path')
        if not isinstance(path, str) or not path:
            continue
        # A repair can use "./file.py" or the workspace-prefixed alias for the same receipt.
        key = review_key(path, workspace) if path.lower().endswith('.py') else os.path.normcase(os.path.normpath(path))
        original.setdefault(key, data.get('before_sha256'))
        writes[key] = data
        last_write = index
    if change:
        if not writes:
            return '本轮没有成功的文件变更回执。'
        changed = {key for key, data in writes.items() if data.get('after_sha256') != original[key]}
        if not changed:
            return '本轮写入未产生可核实的文件内容变化。'
        for target in targets:
            if target.endswith('.py'):
                target = review_key(target, workspace)
            if target in changed:
                continue
            if os.path.dirname(target) or sum(os.path.basename(key) == target for key in changed) != 1:
                return '声明修改的文件与本轮实际变更的文件不符。'
        deleted = {key for key in changed if writes[key]['tool'] == 'delete_file'}
        if re.search(r'已(?:经)?(?:删除|移除)|\bdeleted\b', answer, re.I) and not deleted:
            return '本轮没有成功删除文件的回执。'
        if deleted == changed and re.search(
            r'已(?:经)?(?:修改|更新|创建|保存|写入|生成)|\b(?:edited|updated|created|saved|wrote)\b', answer, re.I,
        ):
            return '本轮只删除了文件，未核实所述的写入或更新。'
    if change or passed:
        for data in writes.values():
            issue = _write_problem(workspace, data)
            if issue:
                return issue
    if passed or ran:
        if not last_test or type(last_test[2]) is not int:
            return '本轮没有可核对的测试退出码。'
        if passed and (not last_test[1] or last_test[2] != 0):
            return '本轮最近一次测试未通过。'
        if passed and last_test[0] < last_write:
            return '最近一次测试早于最后一次文件变更，尚未复测。'
        if passed and unresolved_tests and re.search(r'所有|全部|全量|全绿|\ball\b', answer, re.I):
            return '本轮仍有失败的测试命令没有通过复测，无法确认全部通过。'
        if passed:
            counts = re.findall(r'\b(\d{1,8})\s+passed\b', str(last_test[3]), re.I)
            claimed = re.search(
                r'(\d{1,8})\s*(?:(?:tests?\s+)?passed\b|(?:项|个|条)\s*(?:测试|用例)?(?:全部|均)?通过)',
                answer, re.I,
            )
            if claimed and (not counts or int(counts[-1]) != int(claimed.group(1))):
                return '声明通过的用例数与最近一次测试回执不符或无法核实。'
    return ''
