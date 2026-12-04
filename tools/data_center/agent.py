"""Compatibility exports for the shared, pure-Python Agent runner."""

from __future__ import annotations

from collections.abc import Mapping
import re

from tools.agent_core.runner import AgentRunner as _SharedAgentRunner
from tools.agent_core.contracts import ToolCall, ToolResult, stable_json
from tools.agent_core.hooks import DefaultHarnessHooks, HookDecision, VerifyOutcome

from .policy import _relax_model_arguments


# 仅真实数据查询计入只读查询预算（search_objects / describe_object 属于元数据探查，
# 由总步数上限约束，避免宽表翻阅表结构耗尽查询预算导致永远执行不了 SELECT）。
_QUERY_TOOL_NAMES = frozenset({
    "query_readonly", "query_read_only",
    "sql_query", "read_query", "mongo_read", "redis_read",
})


def _is_query_tool(call: ToolCall) -> bool:
    name = call.name.strip().lower()
    return (
        name in _QUERY_TOOL_NAMES
        or name.startswith("query_")
        or name.endswith("_query")
        or ("query" in name and any(word in name for word in ("read", "select", "execute")))
    )


_DETERMINISTIC_FAILURES = {
    "ARGUMENT_INVALID", "SCOPE_DENIED", "SQL_INVALID", "MULTI_STATEMENT",
    "DIALECT_UNSUPPORTED", "SESSION_NOT_FOUND", "CAPABILITY_UNAVAILABLE",
    "CONNECTOR_UNAVAILABLE", "READ_GUARD_NOT_READY", "PROFILE_MISMATCH",
    "PROFILE_UNAVAILABLE", "SECRET_UNAVAILABLE",
}

# Match quoted tokens and comments before whitespace. Their original bytes
# remain significant, including the newline that terminates a line comment.
_KEY_BOUNDARIES = (
    r"""|\x60(?:\x60\x60|[^\x60])*\x60|(?P<unclosed>['"\x60].*\Z)|"""
    r"/\*.*?(?:\*/|\Z)|(?:--|\#)[^\r\n]*(?:\r\n?|\n|\Z)|(?P<end>;\s*\Z)|(?P<space>\s+)"
)
_QUERY_KEY_PART = re.compile(
    r"\b[nN]?[qQ]'(?:\[.*?\]'|\{.*?\}'|\(.*?\)'|<.*?>'|(?P<delim>\S).*?(?P=delim)')|"
    r''''(?:''|[^'])*'|"(?:""|[^"])*"''' + _KEY_BOUNDARIES, re.S
)
_MYSQL_QUERY_KEY_PART = re.compile(
    r''''(?:\\.|''|[^'\\])*'|"(?:\\.|""|[^"\\])*"''' + _KEY_BOUNDARIES, re.S
)


def _query_key_sql(sql: str) -> str:
    def normalize(part):
        nonlocal unclosed
        if part.lastgroup == "unclosed":
            unclosed = True
        if part.lastgroup == "space":
            return " "
        return "" if part.lastgroup == "end" else part[0]

    sql = sql.strip()
    # A backslash can escape quotes in MySQL and remain literal in Oracle.
    # Keep every complete interpretation; malformed text keeps its exact key.
    patterns = (_QUERY_KEY_PART, _MYSQL_QUERY_KEY_PART) if "\\" in sql else (_QUERY_KEY_PART,)
    variants = []
    for pattern in patterns:
        unclosed = False
        normalized = pattern.sub(normalize, sql).strip()
        if not unclosed:
            variants.append(normalized)
    return stable_json(variants or [sql])


class _QueryFailureGuard:
    """Remember failures for the fixed target of one run, independent of call IDs."""

    def __init__(self):
        self._failures: dict[tuple[str, str], tuple[ToolResult, int]] = {}
        self._unresolved: set[tuple[str, str]] = set()

    def verification_status(self, query_ids: list[str]) -> str:
        if not query_ids:
            return "unverified"
        if self._unresolved:
            return "partial"
        return "evidence"

    @staticmethod
    def _key(call: ToolCall) -> tuple[str, str]:
        arguments = _relax_model_arguments(call.name, dict(call.arguments))
        if call.name == "query_readonly":
            if arguments.get("parameters") is None:
                arguments["parameters"] = {}
            if isinstance(arguments.get("sql"), str):
                arguments["sql"] = _query_key_sql(arguments["sql"])
            arguments.setdefault("row_limit", 100)
        return call.name, stable_json(arguments)

    def before_dispatch(self, call: ToolCall) -> tuple[ToolResult, bool] | None:
        if not _is_query_tool(call):
            return None
        key = self._key(call)
        entry = self._failures.get(key)
        if entry is None:
            return None
        first, attempts = entry
        stage = first.limits.get("failure_stage") or "unknown"
        deterministic = first.code in _DETERMINISTIC_FAILURES or (
            first.code == "POLICY_DENIED" and stage == "sql_policy"
        )
        if not deterministic and attempts == 1:
            return None  # One physical retry for an unknown/temporary failure.
        self._failures[key] = (first, attempts + 1)
        detail = first.data.get("message") if isinstance(first.data, Mapping) else ""
        message = "已拦截与首次失败相同的查询，本次未派发。"
        if detail:
            message += f"首次失败（{first.code}）：{detail} "
        message += "请修正查询参数或 SQL。若连接不可用，请检查连接后再发起新任务。"
        return ToolResult(
            ok=False, code="REPEATED_QUERY_BLOCKED", data={"message": message},
            limits={"first_error_code": first.code, "failure_stage": stage},
        ), attempts >= 2

    def record(self, call: ToolCall, result: ToolResult) -> None:
        if not _is_query_tool(call):
            return
        key = self._key(call)
        if result.ok:
            self._failures.pop(key, None)
            if result.query_id:
                self._unresolved.discard(key)
            return
        self._unresolved.add(key)
        if (result.code in _DETERMINISTIC_FAILURES
            or result.code in {"POLICY_DENIED", "QUERY_FAILED"}
            or result.limits.get("failure_stage") in {"connection", "driver", "projection"}):
            first, attempts = self._failures.get(key, (result, 0))
            self._failures[key] = (first, attempts + 1)


def _apply_final_query_answer(question, text, results, verification):
    ids = verification["query_ids"]
    if verification["verification_status"] != "evidence" or len(ids) != 1:
        return text
    if not re.search(r"多少(?:条|行|个|笔)|(?:总|行|记录|数据|去重)数|数量|计数|"
                     r"\b(?:how many|row count|number of|count)\b", question, re.I):
        return text
    count = next((item.data for item in results if item.ok and item.query_id == ids[0]
                  and isinstance(item.data, Mapping) and type(item.data.get("count_value")) is int
                  and item.data.get("count_kind") in {"rows", "aggregate"}), None)
    if count is None:
        return text
    chinese = bool(re.search(r"[\u3400-\u9fff]", question))
    if count["count_kind"] == "rows":
        label = "匹配记录数" if chinese else "Matching records"
    else:
        label = "聚合计数" if chinese else "Aggregate count"
    answer = f"{label} · {count['count_value']}"
    if re.search(r"解释|分析|为什么|原因|分别|列出|明细|并且|同时|以及|并[给说列]|"
                 r"\b(?:and|why|explain|list|compare)\b", question, re.I):
        note = "模型补充说明（未经核验）" if chinese else "Model commentary (unverified)"
        return f"{answer}\n\n{note}\n{text}"
    verification.update(verified=True, verification_status="verified", answer_source="host_count")
    return answer


class DataCenterHooks(DefaultHarnessHooks):
    """Data-center lifecycle hooks enforcing policy-checked clarification and SQL repair hints."""

    def __init__(self, *, tool_registry=None) -> None:
        self._tool_registry = tool_registry

    def format_repair_hint(self, error, allowed_tools: frozenset[str]) -> str:
        if "query_readonly" in allowed_tools and getattr(error, "tool_name", None) in {"query_readonly", None}:
            return "调用 query_readonly 时 sql 参数必须是单条纯只读 SELECT（不要带 Markdown 代码块），参数需为完整 JSON 对象。"
        return ""

    def pre_tool_use(self, call: ToolCall, ctx) -> HookDecision:
        if call.name != "request_clarification":
            return HookDecision.allow()
        validator = getattr(self._tool_registry, "validate_tool_call", None)
        if callable(validator):
            validated = ToolResult.from_value(validator(call, ctx))
            if not validated.ok:
                return HookDecision.deny_with_result(validated)
            data = validated.data if isinstance(validated.data, Mapping) else {}
            normalized_args = data.get("arguments") if isinstance(data.get("arguments"), Mapping) else data
            question = str(normalized_args.get("question") or "").strip()
            candidates = normalized_args.get("candidate_ids", ())
            if not isinstance(candidates, (list, tuple)):
                candidates = ()
            return HookDecision.halt_clarify(question, candidate_ids=candidates)
        question = str(call.arguments.get("question") or "").strip()
        if not question:
            return HookDecision.halt_policy_blocked("ARGUMENT_INVALID")
        candidates = call.arguments.get("candidate_ids", ())
        if not isinstance(candidates, (list, tuple)):
            candidates = ()
        return HookDecision.halt_clarify(question, candidate_ids=candidates)

    def verify_completion(self, final_text, results, ctx, *, question="", verification=None) -> VerifyOutcome:
        if verification is None:
            return VerifyOutcome(accepted=True, final_text=final_text)
        mutable = dict(verification)
        updated_text = _apply_final_query_answer(question, final_text, results, mutable)
        updates = {k: v for k, v in mutable.items() if verification.get(k) != v}
        return VerifyOutcome(accepted=True, final_text=updated_text, verification_updates=updates)


class AgentRunner(_SharedAgentRunner):
    """Data-center policy adapter over the common execution loop."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("is_query_tool", _is_query_tool)
        if kwargs.get("hooks") is None:
            registry = args[1] if len(args) >= 2 else (kwargs.get("tool_registry") or kwargs.get("tools"))
            kwargs["hooks"] = DataCenterHooks(tool_registry=registry)
        super().__init__(*args, **kwargs)

    def _new_tool_failure_guard(self):
        return _QueryFailureGuard()


DataCenterAgent = AgentRunner
Agent = AgentRunner


def run_agent(context, user_message, model_adapter, tool_registry, **kwargs):
    """Functional compatibility wrapper retaining data-center query budgets."""
    return AgentRunner(model_adapter, tool_registry, **kwargs).run(context, user_message)


__all__ = ["Agent", "AgentRunner", "DataCenterAgent", "DataCenterHooks", "run_agent"]
