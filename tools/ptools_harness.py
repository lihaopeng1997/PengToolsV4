# -*- coding: utf-8 -*-
"""PTools Harness：PengTools 专属内网快捷任务入口。

任务白名单：sql.draft / sql.optimize / sql.rollback / linux.query / mongo.query / redis.query。
无通用 shell、无全盘文件工具；各任务域均经由 ``tools.task_harness`` 路由至专属安全守卫。
"""

from __future__ import annotations

from tools.harness_project import (
    list_tasks,
    load_skill_text,
    resolve_task_file,
)
from tools.intranet_llm import IntranetLlmError
from tools.task_harness import (
    TaskGuardError,
    inspect_task_output,
    run_quick_task,
    strip_markdown_fence,
)

_SQL_FALLBACK = (
    '你是 Oracle SQL 助手。只输出一个 JSON 对象，字段含 summary/intent/objects_used/'
    'selected_fields/condition_interpretation/join_assumptions/risk_level/warnings/sql。'
    'sql 只能是单条草案，禁止分号拼接多语句。不要 DROP DATABASE。'
)
_OPTIMIZE_FALLBACK = (
    '优化用户给出的 Oracle SQL：更清晰、可维护，保持表名。只输出 SQL。'
)
_ROLLBACK_FALLBACK = (
    '你是资深 OceanBase Oracle / Oracle 数据库发版专家，请根据用户给出的升级 SQL 生成安全、可执行的回滚 SQL。\n'
    '严格规则：\n'
    '1. 只输出纯 SQL 与必要的 -- 注释，禁止输出任何前言/结语解释、Markdown 代码块标记或省略号（...）。\n'
    '2. 严禁编造升级前原值！对于 UPDATE / DELETE / ALTER MODIFY / DROP 等无法从升级 SQL 得知原值的语句，'
    '必须使用 /* TODO: 填升级前原值 */ 占位，并在上方用 -- 注释说明需先执行留存查询。\n'
    '3. 对于 INSERT / INSERT ALL：忽略 SYSDATE、SYSTIMESTAMP、CURRENT_DATE、NEXTVAL、TO_CHAR(SYSDATE...) 与超长文本字段，'
    '优先使用主键/唯一业务键字段（如 ID、CODE_TYPE+CODE_VAL、POLICYNO、RISKCODE、COMCODE 等）构造精准 DELETE WHERE 条件，并在 -- 注释中标注需人工核对主键；'
    '多条同表批量 INSERT 若业务主键明确，可按公共分类键 + IN (...) 合并为简洁完整的 DELETE 语句，严禁遗漏任何一条记录或用“其余同上”省略。\n'
    '4. 对于 MERGE INTO：结合 ON 条件拆分「删除本次新增行」的 DELETE 与「还原更新行」的 /* TODO */ 模板。\n'
    '5. 按安全逆序排列回滚语句：先回滚 DML（DELETE/UPDATE/INSERT），再 DROP INDEX/CONSTRAINT/COLUMN，最后 DROP VIEW/SEQUENCE/TABLE；跳过纯 SELECT，末尾无需追加 COMMIT。\n'
    '6. 保持表名、Schema、字段名与原升级 SQL 严格一致，每条语句以分号 ; 结尾。'
)
_LINUX_FALLBACK = (
    '把用户的自然语言转成 Linux 只读查询命令。'
    '只允许 grep/tail/head/cat/ls/stat/ps/df/free/uptime 等查看命令。'
    '禁止 rm/mv/kill/reboot/chmod 与写文件。'
    '只输出 JSON：{"summary":"...","commands":["..."],"risk":"safe"}。'
)
_MONGO_FALLBACK = (
    '你是 MongoDB 只读查询助手。只输出一个 JSON 对象，字段含 summary/intent/database/collection/'
    'operation/filter/projection/pipeline/limit/risk_level/warnings。'
    '只允许 find/count/aggregate 只读查询，禁止 $out/$merge/$where/drop/delete/insert/update。'
)
_REDIS_FALLBACK = (
    '你是 Redis 只读查询助手。只输出一个 JSON 对象，字段含 summary/intent/key/commands/risk_level/warnings。'
    '只允许 SCAN/TYPE/TTL/GET/HGET/HGETALL/LRANGE/SMEMBERS/ZRANGE 等只读命令，禁止写与管理命令。'
)


def get_tasks() -> dict[str, str]:
    """动态返回当前启用的快捷任务映射，避免模块导入期静态快照滞后。"""
    return {item['task']: item['file'] for item in list_tasks(scope='quick_task') if item['enabled']}


def __getattr__(name: str):
    if name == 'TASKS':
        return get_tasks()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def _skill_for(task: str, project: dict | None = None) -> str:
    filename = resolve_task_file(task, scope='quick_task')
    if filename is None:
        raise IntranetLlmError(f'快捷任务不可用：{task}')
    if task == 'sql.optimize':
        fallback = _OPTIMIZE_FALLBACK
    elif task == 'sql.rollback':
        fallback = _ROLLBACK_FALLBACK
    elif task == 'linux.query':
        fallback = _LINUX_FALLBACK
    elif task == 'mongo.query':
        fallback = _MONGO_FALLBACK
    elif task == 'redis.query':
        fallback = _REDIS_FALLBACK
    else:
        fallback = _SQL_FALLBACK
    return load_skill_text(filename, fallback, project=project)


def run_task(
    task: str,
    user_text: str,
    *,
    context: str = '',
    cfg=None,
    completion_fn=None,
    return_structured: bool = False,
):
    """执行一个 PTools 快捷任务：sql.* 默认返回纯净受检 SQL str（return_structured=True 返回含风险与警告的 dict）。"""
    return run_quick_task(
        task,
        user_text,
        context=context,
        cfg=cfg,
        skill_resolver=_skill_for,
        completion_fn=completion_fn,
        structured_sql=bool(return_structured),
    )


__all__ = [
    'IntranetLlmError',
    'TaskGuardError',
    'get_tasks',
    'inspect_task_output',
    'run_task',
    'strip_markdown_fence',
]
