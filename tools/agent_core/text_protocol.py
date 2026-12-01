"""Explicit text tool-call formats used when a gateway does not return native tool_calls.

Qwen and several intranet gateways write calls into the assistant text:

    <tool_call><function=read_file><parameter=path>README.md</parameter></function></tool_call>

Only this markup, or JSON nested inside a tool_call tag, is a call. Prose that
happens to contain a JSON example is not.
"""

from __future__ import annotations

import json
import re
from typing import Any, Collection

from .contracts import stable_json
from .streaming import DEFAULT_MAX_TOOL_ARGUMENT_BYTES, ToolArgumentsError


_TOOL_CALL_BLOCK = re.compile(r"<(?P<wrapper>tool_call|function_call)>\s*(?P<payload>.*?)\s*</(?P=wrapper)>", re.I | re.S)
_FUNCTION_BLOCK = re.compile(
    r"<(?P<tag>function|invoke)(?:=|\s+name=)\s*(?P<quote>[\"']?)(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)\s*>"
    r"\s*(?P<body>.*?)\s*</(?P=tag)>",
    re.I | re.S,
)
_PARAM_BLOCK = re.compile(
    r"<parameter(?:=|\s+name=)\s*(?P<quote>[\"']?)(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)\s*>"
    r"\s*(?P<value>.*?)\s*</parameter>",
    re.I | re.S,
)
_TEXT_CALL_BLOCK = re.compile(f"{_TOOL_CALL_BLOCK.pattern}|{_FUNCTION_BLOCK.pattern}", re.I | re.S)
_TOOL_MARKER = re.compile(r"</?(?:tool_call|function_call)\b|<(?:function|invoke)(?=[=\s])", re.I)
_STREAM_TAG_PREFIXES = ("<tool_call", "</tool_call", "<function_call", "</function_call",
                        "<function=", "<invoke=", "<parameter")
_PARAM_MARKER = re.compile(r"</?parameter\b", re.I)
_JSON_TOOL_ENVELOPE = re.compile(r'^\{\s*"(?:tool_calls|final_answer)"\s*:')

TEXT_PROTOCOL_INSTRUCTION = (
    "需要查数据或调用工具时，输出完整标记，应用会执行并把结果发回。"
    "没有工具结果之前，不要声称已经查完，也不要说自己无法访问数据库或文件系统。格式：\n"
    "<tool_call><function=工具名><parameter=参数名>参数值</parameter></function></tool_call>"
)

# 工具结果不是结束语。数据中心和代码 Agent 的系统提示都带这一句。
EVIDENCE_CONTINUATION_INSTRUCTION = (
    "工具结果只是中间证据，拿到结果后必须继续调用工具或给出基于证据的完整回答，不要只描述计划。"
)

# 只映射到本次允许列表里已经有的工具。目标不在列表中时调用方必须拒绝，不能放宽白名单。
TOOL_NAME_ALIASES = {
    "describe_table": "describe_object",
    "get_columns": "describe_object",
    "list_columns": "describe_object",
    "get_table_schema": "describe_object",
    "get_table_info": "describe_object",
    "search_tables": "search_objects",
    "list_tables": "search_objects",
    "find_tables": "search_objects",
    "execute_sql": "query_readonly",
    "run_sql": "query_readonly",
    "query_sql": "query_readonly",
    "select_query": "query_readonly",
    "execute_query": "query_readonly",
    "sql_query": "query_readonly",
    "find_file": "find_files",
    "glob": "find_files",
    "glob_files": "find_files",
    "locate_files": "find_files",
}


def build_text_tool_instruction(tools: Any) -> str:
    """Build a compact text-protocol tool declaration when native `tools` is rejected at runtime."""
    items: list[str] = []
    if isinstance(tools, (list, tuple)):
        for entry in tools:
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function") if isinstance(entry.get("function"), dict) else entry
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            desc = str(fn.get("description") or "").strip()
            params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
            props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
            req = set(params.get("required") or ())
            sig = ", ".join(f"{k}{'*' if k in req else ''}" for k in props)
            items.append(f"- {name}({sig}): {desc[:120]}")
    if not items:
        return TEXT_PROTOCOL_INSTRUCTION
    return TEXT_PROTOCOL_INSTRUCTION + "\n可用工具：\n" + "\n".join(items)

_INVALID = object()


def _looks_like_json_literal(text: str) -> bool:
    if text[:1] in '{["':
        return True
    if text in {"true", "false", "null"}:
        return True
    body = text[1:] if text[:1] == "-" else text
    return bool(body) and body[0].isdigit()


def coerce_tool_value(raw: str) -> Any:
    """Keep plain text as text. Parse JSON objects, arrays, numbers and booleans."""

    text = str(raw or "").strip()
    if not text:
        return ""
    if not _looks_like_json_literal(text):
        return text
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if value is None:
        return ""
    return value


def _strip_embedded_fence(text: str) -> str:
    """Drop one surrounding ``` / ```json fence. Leave other prose unchanged."""

    raw = str(text or "").strip()
    match = re.fullmatch(r"```(?:json|JSON)?\s*([\s\S]*?)\s*```", raw)
    if match:
        return match.group(1).strip()
    return raw


def _coerce_arguments(raw: Any) -> Any:
    """Return a dict, or ``_INVALID`` when a JSON argument payload cannot be used."""

    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = _strip_embedded_fence(raw)
        if not text:
            return {}
        if text[:1] not in "{[":
            return _INVALID
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return _INVALID
        if isinstance(value, dict):
            return value
        return _INVALID
    return _INVALID


def _call_from_mapping(obj: Any) -> Any:
    """One ``{name, arguments}`` object, or ``_INVALID`` when the shape is unusable."""

    if not isinstance(obj, dict):
        return _INVALID
    name = obj.get("name")
    arguments = None
    if not isinstance(name, str) or not name.strip():
        function = obj.get("function")
        if isinstance(function, dict) and isinstance(function.get("name"), str) and function.get("name").strip():
            name = function.get("name")
            arguments = function.get("arguments", function.get("parameters", function.get("args")))
        else:
            tool = obj.get("tool")
            if isinstance(tool, str) and tool.strip():
                name = tool
                arguments = obj.get("arguments", obj.get("args", obj.get("parameters")))
            else:
                return _INVALID
    if arguments is None:
        if "arguments" in obj:
            arguments = obj.get("arguments")
        elif "args" in obj:
            arguments = obj.get("args")
        elif "parameters" in obj:
            arguments = obj.get("parameters")
        else:
            arguments = {}
    coerced = _coerce_arguments(arguments)
    if coerced is _INVALID:
        return _INVALID
    return {"name": str(name).strip(), "arguments": coerced}


def _calls_from_json_payload(body: str) -> Any:
    """Calls from a JSON object/array, ``None`` when it is not JSON, ``_INVALID`` when it is broken."""

    stripped = _strip_embedded_fence(body)
    if not stripped:
        return None
    if stripped[0] not in "{[":
        return None
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        return _INVALID
    if isinstance(value, dict) and isinstance(value.get("tool_calls"), list) and "name" not in value and "tool" not in value:
        items = value.get("tool_calls")
        if not items:
            return _INVALID
    elif isinstance(value, list):
        items = value
        if not items:
            return _INVALID
    else:
        items = [value]
    calls: list[dict[str, Any]] = []
    for item in items:
        call = _call_from_mapping(item)
        if call is _INVALID:
            return _INVALID
        calls.append(call)
    return calls


def _arguments_from_function_body(body: str) -> dict[str, Any] | None:
    """Accept only a complete sequence of parameter tags or a JSON object."""

    stripped = _strip_embedded_fence(body)
    if not stripped:
        return {}
    if stripped[:1] in "{[":
        coerced = _coerce_arguments(stripped)
        if coerced is _INVALID:
            return None
        return coerced
    arguments: dict[str, Any] = {}
    end = 0
    for match in _PARAM_BLOCK.finditer(stripped):
        name, value = match.group('name', 'value')
        if stripped[end:match.start()].strip() or name in arguments or _PARAM_MARKER.search(value):
            return None
        arguments[name] = coerce_tool_value(value)
        end = match.end()
    return arguments if end and not stripped[end:].strip() else None


def _has_tool_marker(text: str) -> bool:
    return _TOOL_MARKER.search(text) is not None


def _parse_call_blocks(raw: str, pattern: re.Pattern[str], *, allow_prose: bool) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    end = 0
    for block in pattern.finditer(raw):
        gap = raw[end:block.start()]
        if _has_tool_marker(gap) or (not allow_prose and gap.strip()):
            return []
        fields = block.groupdict()
        if fields.get("wrapper"):
            body = fields["payload"]
            parsed = _calls_from_json_payload(body)
            if parsed is None:
                parsed = _parse_call_blocks(body, _FUNCTION_BLOCK, allow_prose=False)
            if parsed is _INVALID or not parsed:
                return []
            calls.extend(parsed)
        else:
            arguments = _arguments_from_function_body(fields["body"])
            if arguments is None:
                return []
            calls.append({"name": fields["name"], "arguments": arguments})
        end = block.end()
    tail = raw[end:]
    if _has_tool_marker(tail) or (not allow_prose and tail.strip()):
        return []
    # Once a complete call was seen, an adjacent unfinished wrapper belongs
    # to that batch. A standalone fragment in ordinary prose stays literal.
    suffix = tail.strip().lower()
    if calls and suffix.startswith(("<tool_", "<function_")) and any(
        name.startswith(suffix) for name in ("<tool_call>", "<function_call>")
    ):
        return []
    return calls


def has_text_tool_syntax(text: str) -> bool:
    return _has_tool_marker(text) or bool(_JSON_TOOL_ENVELOPE.match(_strip_embedded_fence(text)))


def parse_qwen_tool_calls(text: str) -> list[dict[str, Any]] | None:
    """Return parsed calls, [] when markup is present but unusable, or None when absent.

    Accepts the parameter-tag form, ``<tool_call>{name, arguments}</tool_call>``
    (several tags, surrounding prose, a ```json fence, arguments as a JSON
    string) and ``<function=name>{json}</function>``.
    """

    raw = str(text or "")
    if not _has_tool_marker(raw):
        return None
    return _parse_call_blocks(raw, _TEXT_CALL_BLOCK, allow_prose=True)


def resolve_tool_alias(name: str, allowed: Collection[str]) -> str:
    """Map a tool name onto this turn's allow-list. Empty string means reject."""

    cleaned = str(name or "").strip()
    allowed_set = {str(item) for item in allowed if str(item)}
    if cleaned in allowed_set:
        return cleaned
    target = TOOL_NAME_ALIASES.get(cleaned)
    if target and target in allowed_set:
        return target
    return ""


def prepare_text_tool_calls(
    text: str,
    allowed: Collection[str],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """``(calls, None)`` when markup maps onto allowed tools.

    ``(None, None)`` when the text has no tool markup.
    ``(None, "parse_failed"|"tool_rejected")`` when markup cannot be executed.
    A rejected alias is never rewritten onto a tool outside ``allowed``.
    """

    stripped = _strip_embedded_fence(text)
    if _JSON_TOOL_ENVELOPE.match(stripped):
        try:
            envelope = json.loads(stripped)
        except (ValueError, TypeError):
            return None, "parse_failed"
        if not isinstance(envelope, dict) or set(envelope) - {"tool_calls", "final_answer"}:
            return None, "parse_failed"
        parsed = envelope.get("tool_calls", [])
        if not isinstance(parsed, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("name"), str)
            or not isinstance(item.get("arguments"), dict) for item in parsed
        ):
            return None, "parse_failed"
        if not parsed:
            return None, None
    else:
        parsed = parse_qwen_tool_calls(text)
    if parsed is None:
        return None, None
    if not parsed:
        return None, "parse_failed"
    prepared: list[dict[str, Any]] = []
    for item in parsed:
        name = resolve_tool_alias(str(item.get("name") or ""), allowed)
        if not name:
            return None, "tool_rejected"
        arguments = item.get("arguments") or {}
        if not isinstance(arguments, dict):
            return None, "parse_failed"
        prepared.append({"name": name, "arguments": dict(arguments)})
    return prepared, None


def text_tool_argument_error(calls: list[dict[str, Any]], adapter: Any) -> ToolArgumentsError | None:
    """Check each complete text call before releasing any call in its batch."""
    limit = getattr(adapter, "max_tool_argument_bytes", DEFAULT_MAX_TOOL_ARGUMENT_BYTES)
    if type(limit) is not int or limit <= 0:
        limit = DEFAULT_MAX_TOOL_ARGUMENT_BYTES
    for call in calls:
        try:
            size = len(stable_json(call["arguments"]).encode("utf-8"))
        except UnicodeEncodeError:
            return ToolArgumentsError("text tool arguments are not valid UTF-8", tool_name=call["name"])
        if size > limit:
            return ToolArgumentsError(
                "text tool arguments exceed the configured byte limit",
                tool_name=call["name"], argument_bytes=size, reason="tool_argument_bytes",
            )
    return None


def strip_tool_markup(text: str) -> str:
    """Remove tool-call markup and leave the surrounding prose."""

    raw = str(text or "")
    without = _TOOL_CALL_BLOCK.sub("", raw)
    without = _FUNCTION_BLOCK.sub("", without)
    without = re.sub(r"```(?:json|JSON)?\s*```", "", without)
    without = re.sub(r"</(?:tool_call|function_call)\s*>", "", without, flags=re.I)
    marker = _TOOL_MARKER.search(without)
    if marker:
        without = without[:marker.start()]
    lines = [line.rstrip() for line in without.splitlines()]
    compacted: list[str] = []
    blank = False
    for line in lines:
        if not line.strip():
            if compacted and not blank:
                compacted.append("")
            blank = True
            continue
        blank = False
        compacted.append(line)
    return "\n".join(compacted).strip()


def visible_model_text(text: str, *, streaming: bool = False) -> str:
    """去掉工具标记和只含 tool_calls/final_answer 的 JSON，留给界面的正文。"""

    raw = str(text or "")
    if streaming:
        # A transport chunk may end in the middle of a tag or protocol key.
        # This function expects the accumulated turn, never an isolated delta.
        tag_start = raw.rfind("<")
        if tag_start >= 0:
            tail = raw[tag_start:].lower()
            if ">" not in tail and any(tag.startswith(tail) for tag in _STREAM_TAG_PREFIXES):
                raw = raw[:tag_start]
        json_start = raw.rfind("{")
        if json_start >= 0:
            tail = re.sub(r"\s+", "", raw[json_start:])
            if any(marker.startswith(tail) for marker in ('{"tool_calls":', '{"final_answer":')):
                raw = raw[:json_start]
    cleaned = strip_tool_markup(raw)
    pieces: list[str] = []
    index = 0
    while True:
        match = re.search(r'\{\s*"(?:tool_calls|final_answer)"\s*:', cleaned[index:], flags=re.I)
        if match is None:
            pieces.append(cleaned[index:])
            break
        start = index + match.start()
        pieces.append(cleaned[index:start])
        blob = _balanced_json_object(cleaned, start)
        if not blob:
            if streaming:
                pieces.append(_streaming_final_answer(cleaned, start))
            else:
                pieces.append(cleaned[start:])
            break
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            pieces.append(blob)
        else:
            if not isinstance(data, dict) or set(data) - {"tool_calls", "final_answer"}:
                pieces.append(blob)
            elif isinstance(data.get("final_answer"), str):
                pieces.append(data["final_answer"])
        index = start + len(blob)
    return strip_tool_markup("".join(pieces))


def _streaming_final_answer(text: str, start: int) -> str:
    """Show the opened ``final_answer`` string before its closing brace arrives."""

    tail = text[start:]
    match = re.match(r'\{\s*"final_answer"\s*:\s*', tail, flags=re.I)
    if match is None:
        return ""
    value_at = start + match.end()
    if value_at >= len(text) or text[value_at] != '"':
        return ""
    return _partial_json_string(text, value_at)


def _partial_json_string(text: str, start: int) -> str:
    """Decode a JSON string that may still be missing its closing quote."""

    if start >= len(text) or text[start] != '"':
        return ""
    chars: list[str] = []
    index = start + 1
    simple = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/"}
    while index < len(text):
        char = text[index]
        if char == "\\":
            if index + 1 >= len(text):
                break
            nxt = text[index + 1]
            if nxt in simple:
                chars.append(simple[nxt])
                index += 2
                continue
            if nxt == "u":
                hexpart = text[index + 2:index + 6]
                if len(hexpart) < 4 or re.fullmatch(r"[0-9a-fA-F]{4}", hexpart) is None:
                    break
                chars.append(chr(int(hexpart, 16)))
                index += 6
                continue
            break
        if char == '"':
            break
        chars.append(char)
        index += 1
    return "".join(chars)


def _balanced_json_object(text: str, start: int) -> str:
    if start >= len(text) or text[start] != "{":
        return ""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return ""


class UnifiedTextProtocolAdapter:
    """Shared adapter wrapping a streaming model adapter with text tool-call recovery.

    Handles:
    1. Streaming suppression of ``<tool_call>`` / ``<function=...>`` / JSON tool
       envelopes so markup never flashes in visible UI text deltas.
    2. Post-turn recovery of explicit ``<tool_call>`` / ``<function=...>`` tags
       and strict ``{"tool_calls": [...], "final_answer": "..."}`` JSON envelopes,
       strictly gated against ``allowed_names`` (plus safe ``TOOL_NAME_ALIASES``).
    3. Leaving broken markup untouched on ``turn.text`` when ``tool_calls`` is
       empty so ``AgentRunner`` can run its bounded format-repair retry loop.
    """

    def __init__(
        self,
        inner: Any,
        allowed_names: Collection[str],
        *,
        fallback_recovery: Any = None,
    ) -> None:
        self._inner = inner
        self._allowed = frozenset(str(item) for item in allowed_names if str(item))
        self._fallback_recovery = fallback_recovery

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def complete_turn(self, request: Any, *, cancellation: Any, on_delta: Any) -> Any:
        from .contracts import AgentTurn, ModelDelta, ToolCall
        import uuid

        raw_text = ""
        visible_text = ""

        def display_delta(delta: Any) -> None:
            nonlocal raw_text, visible_text
            kind = str(getattr(delta, "kind", "") or "")
            if kind not in {"text", "text_delta", "model_text_delta"}:
                if on_delta is not None:
                    on_delta(delta)
                return
            raw_text += str(getattr(delta, "text", "") or "")
            shown = visible_model_text(raw_text, streaming=True)
            if shown.startswith(visible_text) and len(shown) > len(visible_text):
                if on_delta is not None:
                    on_delta(ModelDelta(kind="text_delta", text=shown[len(visible_text):]))
                visible_text = shown

        turn = self._inner.complete_turn(
            request,
            cancellation=cancellation,
            on_delta=display_delta if on_delta is not None else None,
        )
        if getattr(turn, "tool_calls", None) or not str(getattr(turn, "text", "") or "").strip():
            return turn

        text = str(turn.text or "")
        prepared, failure = prepare_text_tool_calls(text, self._allowed)
        if prepared is None and not failure:
            stripped = _strip_embedded_fence(text.strip())
            if _JSON_TOOL_ENVELOPE.match(stripped):
                envelope = json.loads(stripped)  # Validated by prepare_text_tool_calls.
                answer = envelope.get("final_answer")
                if isinstance(answer, str):
                    return AgentTurn(
                        text=answer,
                        finish_reason=getattr(turn, "finish_reason", "stop") or "stop",
                        usage=getattr(turn, "usage", None) or {},
                        model_id=str(getattr(turn, "model_id", "") or ""),
                        response_complete=getattr(turn, "response_complete", None),
                    )

        if prepared is None and not failure and callable(self._fallback_recovery):
            extra = self._fallback_recovery(text)
            if extra:
                prepared = [
                    {"name": str(item.get("tool") or item.get("name") or ""), "arguments": dict(item.get("args") or item.get("arguments") or {})}
                    for item in extra
                ]

        if failure or (prepared is not None and len(prepared) > 8):
            return turn
        if not prepared:
            if raw_text and on_delta is not None and getattr(turn, "response_complete", None) is not False:
                final = visible_model_text(text)
                if final.startswith(visible_text) and len(final) > len(visible_text):
                    on_delta(ModelDelta(kind="text_delta", text=final[len(visible_text):]))
            return turn
        reason = getattr(turn, "finish_reason", None)
        error = text_tool_argument_error(prepared, self._inner)
        if error is None and (
            getattr(turn, "response_complete", None) is False or reason in {"length", "max_tokens", "content_filter"}
        ):
            failure_kind = "invalid_arguments" if reason in {"length", "max_tokens"} else "missing_terminal"
            error = ToolArgumentsError("text tool response is incomplete", reason=failure_kind)
        if error is not None:
            from .model_adapter import MalformedToolCallError

            raise MalformedToolCallError(
                error,
                finish_reason=reason or None, stage="finalize", usage=getattr(turn, "usage", None),
            )
        return AgentTurn(
            text=visible_model_text(text),
            tool_calls=tuple(
                ToolCall(f"text-call-{uuid.uuid4().hex[:12]}", item["name"], dict(item.get("arguments") or {}))
                for item in prepared
            ),
            finish_reason="tool_calls",
            usage=getattr(turn, "usage", None) or {},
            model_id=str(getattr(turn, "model_id", "") or ""),
            response_complete=getattr(turn, "response_complete", None),
        )
