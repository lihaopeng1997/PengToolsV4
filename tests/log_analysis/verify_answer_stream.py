"""Final answers stream as display-only bubbles, then yield to final_text."""
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ssh_session'))
import _isolation  # noqa: E402,F401  (redirect HOME/config before imports)

from PyQt6.QtWidgets import QApplication

app = QApplication([])

from tools.agent_core.contracts import AgentTurn, CancellationToken, ModelDelta as Delta
from tools.agent_core.model_adapter import ModelAdapter
from tools.log_analysis.runtime import TextCalls, analyze
from tools.log_analysis.service import LogService
from ui.log_analysis.workspace import LogAnalysisWorkspace

PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(f'{("PASS" if cond else "FAIL")}  {name}' + (f'  [{detail}]' if detail and not cond else ''))


class ScriptAdapter:
    def __init__(self, deltas, text='最终答案'):
        self.turns = [(deltas, text)]

    def complete_turn(self, request, *, cancellation, on_delta):
        deltas, text = self.turns.pop(0)
        for delta in deltas:
            on_delta(delta)
        return AgentTurn(text=text, response_complete=True)


def streamed(deltas):
    seen = []
    TextCalls(ScriptAdapter(deltas), delta_sink=lambda kind, text: seen.append((kind, text))).complete_turn(
        None, cancellation=None, on_delta=lambda delta: None)
    return seen


def texts(events):
    return [text for kind, text in events if kind == 'model_text_delta']


print('--- 正文防护 ---')
normal = streamed([Delta('text_delta', '你好'), Delta('text_delta', '，世界')])
check('每轮开始会发 reset', normal[0] == ('model_turn_reset', ''))
check('普通回答逐段推送', texts(normal) == ['你好', '，世界'], str(texts(normal)))

check('以 <tool_call> 开头不推', texts(streamed([Delta('text_delta', '<tool_call>{"name":"x"}')])) == [])
check('以 { 开头不推', texts(streamed([Delta('text_delta', '{')])) == [])
check('以 ```json 开头不推', texts(streamed([Delta('text_delta', '```json\n{}')])) == [])

mid = texts(streamed([
    Delta('text_delta', '看到现象 '),
    Delta('text_delta', '<tool'),
    Delta('text_delta', '_call><x>'),
]))
check('中途 tool_call 停推且无残片', mid == ['看到现象 '], str(mid))
check('思考转发保持不变',
      ('model_reasoning_delta', '想') in streamed([Delta('reasoning_delta', '想'), Delta('text_delta', '答')]))

print('--- 结果只留 final_text ---')


class _Bar:
    def value(self):
        return 0

    def maximum(self):
        return 0

    def setValue(self, value):
        return None


class _Chat:
    def __init__(self):
        self.role = ''
        self.chunks = []

    @property
    def stream_role(self):
        return self.role

    def begin_stream(self, label, *, role='thinking'):
        self.role = role
        self.chunks.append(('begin', role, label))

    def append_stream(self, text):
        self.chunks.append(('append', text))

    def end_stream(self):
        self.role = ''

    def discard_answer_preview(self):
        if self.role == 'assistant':
            self.end_stream()

    def set_messages(self, messages):
        self.role = ''

    def append_message(self, message):
        self.chunks.append(('msg', message.get('text')))

    def verticalScrollBar(self):
        return _Bar()


ws = SimpleNamespace(selected_id='t', chat=_Chat(), chats={}, _thinking={},
                     _thinking_pending={}, _thinking_active={}, _answer_preview={},
                     jump=SimpleNamespace(hide=lambda: None, show=lambda: None),
                     reports={}, report_baselines={},
                     draft=SimpleNamespace(toPlainText=lambda: '', setPlainText=lambda text: None),
                     right_tabs=SimpleNamespace(setCurrentIndex=lambda index: None))
for name in ('_apply_deltas', '_append_answer_preview', '_clear_answer_preview',
             '_replay_thinking', '_thinking_round', '_activate_thinking_round',
             '_shift_thinking', 'append_chat', '_drain_analysis_events'):
    setattr(ws, name, (lambda n: lambda *a, **k: getattr(LogAnalysisWorkspace, n)(ws, *a, **k))(name))
LogAnalysisWorkspace._apply_deltas(ws, [
    ('t', 'model_text_delta', '临时'),
    ('t', 'model_text_delta', '半截'),
])
check('临时气泡不进 chats', ws.chats == {} and ''.join(ws._answer_preview['t']) == '临时半截')


class _Events:
    def drain_events(self):
        return [('result', ('t', '质检后的最终回答', 'chat'))]


ws.service = _Events()
LogAnalysisWorkspace._drain_analysis_events(ws)
check('结果到达后只剩 final_text',
      ws.chats.get('t') == [{'role': 'assistant', 'text': '质检后的最终回答'}], str(ws.chats))
check('临时缓冲已清空', 't' not in ws._answer_preview)

print('--- history 与 DeepSeek ---')


class _Task:
    id = 't'
    thread = None

    def snapshot(self, blocking=True):
        return {'id': 't', 'path': 'offline.log', 'events': []}

    def stop(self):
        return None

    def read_range(self, *args, **kwargs):
        return None


visible_states = []


def _analyzer(snapshot, question, model_id, token, **kwargs):
    kwargs['progress']('internal_phase_marker', 'internal_payload_marker')
    visible_states.append(service.analysis_activity('t')['state'])
    kwargs['progress']('model_reasoning_delta', '思考不该进历史')
    kwargs['progress']('model_text_delta', '工具轮临时正文')
    kwargs['progress']('model_turn_reset', '')
    return SimpleNamespace(final_text='质检后的最终回答', error='', status=SimpleNamespace(value='ok'))


def run_service(service):
    service.tasks['t'] = _Task()
    service.enqueue('t', '问题', 'model', kind='chat')
    deadline = time.monotonic() + 5
    while service.analysis_activity('t')['busy'] and time.monotonic() < deadline:
        time.sleep(0.02)
    service.close()
    service.join(1)
    return service.drain_events()


service = LogService(store=None, analyzer=_analyzer)
events = run_service(service)
check('未知状态只显示通用标签', visible_states == ['正在处理'], str(visible_states))
check('流重置排在临时正文之后、最终结果之前',
      [(bucket, payload[1]) for bucket, payload in events][-3:]
      == [('delta', 'model_text_delta'), ('delta', 'model_turn_reset'), ('result', '质检后的最终回答')])
history = service.history.get('t', [])
check('history 只有 final_text、没有思考',
      history and history[-1]['role'] == 'assistant'
      and history[-1]['content'].startswith('质检后的最终回答')
      and '思考不该进历史' not in str(history)
      and '工具轮临时正文' not in str(history)
      and 'internal_phase_marker' not in str(history), str(history))


answer = '可能原因是连接池耗尽，当前事件缺失线程栈证据。\n下一步检查连接池等待队列与连接释放时间。'
envelope = json.dumps({'tool_calls': [], 'final_answer': answer}, ensure_ascii=False)
standalone = TextCalls(ScriptAdapter([], envelope)).complete_turn(None, cancellation=None, on_delta=lambda delta: None)
check('独立诊断调用仍直接拿到正文', standalone.text == answer and not standalone.tool_calls)
adapter = ScriptAdapter([Delta('reasoning_delta', '仅供预览'), Delta('text_delta', envelope[:3]),
                         Delta('text_delta', envelope[3:]), Delta('usage', usage={'completion_tokens': 37})], envelope)
turns = []


def _analyze_stream(*args, **kwargs):
    result = analyze(*args, adapter=adapter, **kwargs)
    turns.append(result)
    return result


service = LogService(store=None, analyzer=_analyze_stream)
events = run_service(service)
check('日志 Agent 流式 JSON 最终仅保留正文', len(turns) == 1 and turns[0].final_text == answer
      and turns[0].budget['model_turns'] == 1 and not turns[0].tool_results and turns[0].messages[-1]['content'] == answer,
      f'原始 JSON 成为最终回答={bool(turns and turns[0].final_text == envelope)}')
check('日志流式用量只计一次', turns and turns[0].budget['output_tokens'] == 37)
check('日志结果与历史不含协议外壳和思考', [item[1] for kind, item in events if kind == 'result'] == [answer]
      and service.history.get('t', [None])[-1] == {'role': 'assistant', 'content': answer})
check('日志思考仅供预览，JSON 不进入临时气泡',
      ('delta', ('t', 'model_reasoning_delta', '仅供预览')) in events
      and not any(kind == 'delta' and item[1] == 'model_text_delta' for kind, item in events))

for label, raw, pieces in (
    ('普通分片不重复', answer, [answer[:5], answer[5:]]),
    ('非流式 JSON', envelope, []),
):
    result = analyze(_Task().snapshot(), '问题', 'model', CancellationToken(),
                     adapter=ScriptAdapter([Delta('text_delta', part) for part in pieces], raw))
    check('日志 ' + label, result.final_text == answer and result.budget['model_turns'] == 1)

example = '<tool_call>{"name":"list_events","arguments":{}}</tool_call>'
for label, first, count in (
    ('final_answer 内的工具示例绝不执行', json.dumps({'final_answer': example}), 0),
    ('独立工具调用只执行一次', example, 1),
):
    adapter = ScriptAdapter([Delta('text_delta', first)], first)
    adapter.turns.append(([Delta('text_delta', answer)], answer))
    result = analyze(_Task().snapshot(), '问题', 'model', CancellationToken(), adapter=adapter)
    check('日志 ' + label, result.budget['tool_calls'] == count and len(result.tool_results) == count
          and result.final_text == answer)


class _DeepSeek:
    strict_tool_envelope = False

    def _provider(self):
        return 'deepseek'


hidden = []
returned = ModelAdapter._emit(_DeepSeek(), hidden.append, {'kind': 'reasoning_delta', 'text': '隐藏的思考'})
check('DeepSeek 关闭 expose_reasoning 时没有思考文本',
      hidden == [] and returned.text == '' and returned.kind == 'reasoning_delta',
      str((hidden, returned)))

print()
try:
    _isolation.assert_untouched()
    check('未触碰真实数据目录与用户配置', True)
except AssertionError as exc:
    check('未触碰真实数据目录与用户配置', False, str(exc))

print(f'RESULT: {len(PASS)} passed, {len(FAIL)} failed')
if FAIL:
    print('FAILED:', FAIL)
sys.exit(1 if FAIL else 0)
