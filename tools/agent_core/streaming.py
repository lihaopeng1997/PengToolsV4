"""Incremental, UI-independent parsing for the data-center model stream.

The data-center Agent receives an OpenAI-compatible Server-Sent Events (SSE)
response.  A response is allowed to be split at any byte boundary: a chunk
can end in the middle of an UTF-8 code point, an SSE line, a JSON document, or
the arguments for a tool call.  This module keeps those boundaries out of the
consumer-facing protocol.

Only the explicit model fields used by the data-center UI are exposed.  In
particular, text that merely looks like JSON (or a ``<think>`` tag) is kept as
text and never becomes a tool call.

This module intentionally has no Qt, database, network, or data-center
``contracts`` dependency.  The small dictionaries returned by
``ModelStreamParser`` are the hand-off format for the adapter layer; the
adapter can translate them to the shared contracts when that layer is wired.
"""

from __future__ import annotations

from codecs import getincrementaldecoder
from dataclasses import dataclass
import json
from uuid import uuid4
from typing import Any, Iterable, Iterator, Mapping


class StreamingError(ValueError):
    """Base error for malformed or incomplete stream data."""


class SSEProtocolError(StreamingError):
    """Raised when an SSE event exceeds the configured boundary or is invalid."""


class SSEModelError(SSEProtocolError):
    """The model explicitly returned an error frame."""


class ToolArgumentsError(StreamingError):
    """Raised when a completed tool call does not contain JSON object arguments."""

    def __init__(self, message: str, *, tool_name: str = "", argument_bytes: int | None = None,
                 reason: str = "invalid_arguments"):
        super().__init__(message)
        self.tool_name = tool_name
        self.argument_bytes = argument_bytes
        self.reason = reason


class StreamingLimitError(StreamingError):
    """Raised when a stream budget other than an individual tool limit is exceeded."""


DEFAULT_MAX_REASONING_BYTES = 64 * 1024
DEFAULT_MAX_TEXT_BYTES = 128 * 1024
DEFAULT_MAX_TOOL_ARGUMENT_BYTES = 32 * 1024


def _utf8_size(value: str) -> int:
    return len(str(value).encode("utf-8"))


def _positive_limit(name: str, value: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """One dispatched SSE event.

    ``data`` contains the SSE ``data:`` fields joined by a newline, as
    required by the SSE protocol.  Comment heartbeats never produce an
    event.  ``event`` defaults to ``message`` when the wire event omitted an
    event name.
    """

    data: str
    event: str = "message"
    event_id: str | None = None
    retry: int | None = None

    @property
    def id(self) -> str | None:
        """Alias matching the common SSE client spelling."""

        return self.event_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "data": self.data,
            "event": self.event,
            "id": self.event_id,
            "retry": self.retry,
        }


class IncrementalSSEDecoder:
    """Decode arbitrary byte chunks into complete :class:`SSEEvent` values.

    UTF-8 decoding is incremental, so a split multi-byte character is not
    decoded until all its bytes have arrived.  The line reader accepts LF, CR,
    and CRLF boundaries.  ``finish`` flushes the decoder and dispatches a
    final event when a peer closed the response without a trailing blank line.
    """

    def __init__(
        self,
        *,
        max_event_chars: int = 2 * 1024 * 1024,
        max_event_bytes: int | None = None,
    ) -> None:
        self.max_event_chars = _positive_limit("max_event_chars", max_event_chars)
        self.max_event_bytes = (
            None if max_event_bytes is None else _positive_limit("max_event_bytes", max_event_bytes)
        )
        self._decoder = getincrementaldecoder("utf-8")(errors="replace")
        self._line = ""
        self._skip_lf = False
        self._data: list[str] = []
        self._data_chars = 0
        self._data_bytes = 0
        self._event_name = ""
        self._event_id: str | None = None
        self._retry: int | None = None
        self._last_event_id: str | None = None
        self._finished = False

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def last_event_id(self) -> str | None:
        return self._last_event_id

    def feed(self, chunk: bytes | bytearray | memoryview | str) -> list[SSEEvent]:
        """Consume one arbitrary chunk and return newly completed events."""

        if self._finished:
            raise RuntimeError("cannot feed an SSE decoder after finish")
        if isinstance(chunk, str):
            # This is useful for deterministic unit fixtures.  Production
            # transports should pass bytes so UTF-8 boundaries stay visible.
            raw = chunk.encode("utf-8")
        elif isinstance(chunk, (bytes, bytearray, memoryview)):
            raw = bytes(chunk)
        else:
            raise TypeError("SSE chunks must be bytes-like or str")
        if not raw:
            return []
        text = self._decoder.decode(raw, final=False)
        return self._feed_text(text)

    def _feed_text(self, text: str) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        for character in text:
            if character == "\r":
                events.extend(self._finish_line())
                self._skip_lf = True
                continue
            if character == "\n":
                if self._skip_lf:
                    # The CR already terminated this line.
                    self._skip_lf = False
                    continue
                events.extend(self._finish_line())
                continue
            self._skip_lf = False
            self._line += character
            # A data field can be split over many chunks, so this bound is
            # checked on the line itself as well as on the accumulated event.
            if len(self._line) > self.max_event_chars:
                raise SSEProtocolError("SSE line exceeds the configured limit")
            if self.max_event_bytes is not None and _utf8_size(self._line) > self.max_event_bytes:
                raise StreamingLimitError("SSE line exceeds the configured byte limit")
        return events

    def _finish_line(self) -> list[SSEEvent]:
        line = self._line
        self._line = ""
        return self._consume_line(line)

    def _consume_line(self, line: str) -> list[SSEEvent]:
        if line == "":
            return self._dispatch_event()
        if line.startswith(":"):
            # Comment lines are normally heartbeat keep-alives.  They do not
            # dispatch an SSE event and must not reset an accumulated event.
            return []

        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""

        if field == "data":
            self._data.append(value)
            self._data_chars += len(value)
            self._data_bytes += _utf8_size(value)
            if self._data_chars + max(0, len(self._data) - 1) > self.max_event_chars:
                raise SSEProtocolError("SSE event exceeds the configured limit")
            if self.max_event_bytes is not None:
                separator_bytes = max(0, len(self._data) - 1)
                if self._data_bytes + separator_bytes > self.max_event_bytes:
                    raise StreamingLimitError("SSE event exceeds the configured byte limit")
        elif field == "event":
            self._event_name = value
        elif field == "id":
            # The SSE spec ignores an id containing NUL.  Keeping that rule
            # avoids making a malformed wire value look like a real call id.
            if "\x00" not in value:
                self._event_id = value
                self._last_event_id = value
        elif field == "retry":
            try:
                retry = int(value)
            except (TypeError, ValueError):
                retry = None
            if retry is not None and retry >= 0:
                self._retry = retry
        # Unknown fields are intentionally ignored by SSE.
        return []

    def _dispatch_event(self) -> list[SSEEvent]:
        if not self._data:
            # Event fields without data do not dispatch.  They are cleared at
            # a blank line just like a normal event.
            self._event_name = ""
            self._event_id = None
            self._retry = None
            return []
        event = SSEEvent(
            data="\n".join(self._data),
            event=self._event_name or "message",
            event_id=self._event_id,
            retry=self._retry,
        )
        self._data = []
        self._data_chars = 0
        self._data_bytes = 0
        self._event_name = ""
        self._event_id = None
        self._retry = None
        return [event]

    def finish(self) -> list[SSEEvent]:
        """Flush the UTF-8 and line buffers and close the decoder."""

        if self._finished:
            return []
        events: list[SSEEvent] = []
        tail = self._decoder.decode(b"", final=True)
        if tail:
            events.extend(self._feed_text(tail))
        # A response is allowed to end after data without an extra blank
        # line.  Treat the unterminated line as a normal line, then dispatch
        # the accumulated data event.
        if self._line:
            events.extend(self._finish_line())
        events.extend(self._dispatch_event())
        self._finished = True
        return events


# Common spellings used by callers and tests.
SSEParser = IncrementalSSEDecoder
SseParser = IncrementalSSEDecoder


def iter_sse_events(chunks: Iterable[bytes | bytearray | memoryview | str]) -> Iterator[SSEEvent]:
    """Yield complete SSE events from an iterable of arbitrary chunks."""

    decoder = IncrementalSSEDecoder()
    for chunk in chunks:
        yield from decoder.feed(chunk)
    yield from decoder.finish()


@dataclass(slots=True)
class _ToolAccumulator:
    index: int
    order: int
    call_id: str = ""
    name: str = ""
    arguments: str = ""


def _text_content(value: Any) -> str:
    """Extract explicit text parts without interpreting their contents."""

    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and item.get("type") in ("text", "output_text"):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


_DEFAULT_REASONING_FIELDS = ("reasoning_content", "reasoning_summary")


def _reasoning_value(value: Any) -> str:
    """Extract a configured reasoning value without guessing its meaning."""

    text = _text_content(value)
    if text:
        return text
    if isinstance(value, Mapping):
        # A configured field may be an object whose documented display value
        # is one of these explicit members.  The object itself is never
        # rendered as reasoning merely because it is named ``reasoning``.
        parts: list[str] = []
        for key in ("content", "summary", "reasoning_content", "reasoning_summary"):
            nested = _text_content(value.get(key))
            if nested:
                parts.append(nested)
        return "".join(parts)
    return ""


def _mapping_value(mapping: Mapping[str, Any], field_name: str) -> Any:
    """Look up a top-level or explicitly dotted configured field."""

    current: Any = mapping
    for part in field_name.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _reasoning_content(delta: Mapping[str, Any], reasoning_fields: tuple[str, ...]) -> str:
    """Read explicit reasoning fields plus the host-configured whitelist."""

    parts: list[str] = []
    seen: set[str] = set()
    for key in (*_DEFAULT_REASONING_FIELDS, *reasoning_fields):
        if key in seen:
            continue
        seen.add(key)
        text = _reasoning_value(_mapping_value(delta, key))
        if text:
            parts.append(text)
    return "".join(parts)


class ModelStreamParser:
    """Turn OpenAI-compatible SSE payloads into display and call deltas.

    ``feed`` only returns incremental events.  Tool arguments are accumulated
    privately; call :meth:`finalize_tool_calls` after the stream is complete to
    obtain executable-shaped dictionaries.  This makes it impossible for a
    consumer of incremental events to mistake a half JSON argument for a
    complete call.
    """

    def __init__(
        self,
        *,
        max_event_chars: int = 2 * 1024 * 1024,
        max_event_bytes: int | None = None,
        reasoning_fields: Iterable[str] | None = (),
        capture_reasoning_content: bool = False,
        max_reasoning_bytes: int = DEFAULT_MAX_REASONING_BYTES,
        max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES,
        max_tool_argument_bytes: int = DEFAULT_MAX_TOOL_ARGUMENT_BYTES,
        split_think_tags: bool = True,
    ) -> None:
        from tools.llm_transport import ThinkTagStreamFilter

        self.max_reasoning_bytes = _positive_limit("max_reasoning_bytes", max_reasoning_bytes)
        self.max_text_bytes = _positive_limit("max_text_bytes", max_text_bytes)
        self.max_tool_argument_bytes = _positive_limit(
            "max_tool_argument_bytes", max_tool_argument_bytes
        )
        configured_fields: list[str] = []
        for value in reasoning_fields or ():
            field_name = str(value or "").strip()
            if field_name and field_name not in configured_fields:
                configured_fields.append(field_name)
        self.reasoning_fields = tuple(configured_fields)
        self._capture_reasoning_content = bool(capture_reasoning_content)
        self._private_reasoning_parts: list[str] = []
        self._private_reasoning_bytes = 0
        self._private_reasoning_seen = False
        self._reasoning_truncated = False
        self._think_filter = ThinkTagStreamFilter() if split_think_tags else None
        self.sse = IncrementalSSEDecoder(
            max_event_chars=max_event_chars,
            max_event_bytes=max_event_bytes,
        )
        self._tools: dict[int, _ToolAccumulator] = {}
        self._tool_list: list[_ToolAccumulator] = []
        self._tools_by_id: dict[str, _ToolAccumulator] = {}
        self._generated_id_prefix = f"call_{uuid4().hex}_"
        self._next_order = 0
        self._usage: dict[str, Any] = {}
        self._finish_reason: str | None = None
        self._argument_overflow: tuple[str, int] | None = None
        self._model_id = ""
        self._done = False
        self._finished = False
        self._reasoning_bytes = 0
        self._text_bytes = 0

    @property
    def usage(self) -> dict[str, Any]:
        return dict(self._usage)

    @property
    def finish_reason(self) -> str | None:
        return self._finish_reason

    @property
    def tool_argument_bytes(self) -> int:
        return sum(_utf8_size(state.arguments) for state in self._tool_list)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def done(self) -> bool:
        return self._done

    @property
    def reasoning_truncated(self) -> bool:
        return self._reasoning_truncated

    def _emit_bounded_reasoning(self, reasoning: str, out: list[dict[str, Any]]) -> None:
        """Emit reasoning deltas up to ``max_reasoning_bytes`` and gracefully truncate."""
        if not reasoning:
            return
        if self._reasoning_bytes >= self.max_reasoning_bytes:
            self._reasoning_truncated = True
            return
        chunk_bytes = _utf8_size(reasoning)
        remaining = self.max_reasoning_bytes - self._reasoning_bytes
        if chunk_bytes > remaining:
            self._reasoning_truncated = True
            clipped = reasoning.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
            if clipped:
                self._reasoning_bytes += _utf8_size(clipped)
                out.append({"kind": "reasoning_delta", "text": clipped})
            return
        self._reasoning_bytes += chunk_bytes
        out.append({"kind": "reasoning_delta", "text": reasoning})

    def _emit_bounded_text(self, text: str, out: list[dict[str, Any]]) -> None:
        if not text:
            return
        self._text_bytes += _utf8_size(text)
        if self._text_bytes > self.max_text_bytes:
            raise StreamingLimitError("text stream exceeds the configured byte limit")
        out.append({"kind": "text_delta", "text": text})

    def _private_reasoning_content(self) -> tuple[bool, str, int]:
        """Return the bounded raw continuation only to the owning adapter."""

        return (
            self._private_reasoning_seen,
            "".join(self._private_reasoning_parts),
            self._private_reasoning_bytes,
        )

    def _clear_private_reasoning_content(self) -> None:
        """Drop parser-owned raw thinking after the adapter has handled it."""

        self._private_reasoning_parts.clear()
        self._private_reasoning_bytes = 0
        self._private_reasoning_seen = False

    def feed(self, chunk: bytes | bytearray | memoryview | str) -> list[dict[str, Any]]:
        if self._finished:
            raise RuntimeError("cannot feed a model parser after finish")
        if self._done:
            # A well-behaved server closes after [DONE].  Ignore late bytes so
            # they cannot append content to a completed run.
            return []
        result: list[dict[str, Any]] = []
        for event in self.sse.feed(chunk):
            result.extend(self._consume_sse_event(event))
        return result

    def _consume_sse_event(self, event: SSEEvent) -> list[dict[str, Any]]:
        payload = event.data.strip()
        if not payload:
            return []
        if payload == "[DONE]":
            self._done = True
            return [{"kind": "turn_done"}]
        event_kind = str(event.event or "").strip().lower()
        if event_kind in {"ping", "heartbeat", "keepalive"} and not payload.startswith("{"):
            return []
        try:
            value = json.loads(payload)
        except (TypeError, ValueError) as exc:
            # Intranet proxies/gateways occasionally flush adjacent `data:`
            # frames separated by `\n` instead of `\n\n` (e.g. final chunk +
            # `[DONE]` or two chunk objects). Accept only when every non-empty
            # line is a valid JSON object or `[DONE]`.
            if "\n" in payload:
                lines = [ln.strip() for ln in payload.splitlines() if ln.strip()]
                parsed_lines: list[Mapping[str, Any] | str] = []
                all_valid = bool(lines)
                for ln in lines:
                    if ln == "[DONE]":
                        parsed_lines.append("[DONE]")
                        continue
                    try:
                        item = json.loads(ln)
                    except (TypeError, ValueError):
                        all_valid = False
                        break
                    if not isinstance(item, Mapping):
                        all_valid = False
                        break
                    parsed_lines.append(item)
                if all_valid:
                    combined: list[dict[str, Any]] = []
                    for item in parsed_lines:
                        if item == "[DONE]":
                            self._done = True
                            combined.append({"kind": "turn_done"})
                            break
                        combined.extend(self._consume_payload(item))
                    return combined
            raise SSEProtocolError("SSE data is not valid JSON") from exc
        if not isinstance(value, Mapping):
            raise SSEProtocolError("SSE JSON payload must be an object")
        return self._consume_payload(value)

    def feed_json(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Consume one already-decoded JSON payload (useful for tests)."""

        if self._finished or self._done:
            return []
        if not isinstance(payload, Mapping):
            raise SSEProtocolError("model JSON payload must be an object")
        return self._consume_payload(payload)

    def _consume_payload(self, value: Mapping[str, Any]) -> list[dict[str, Any]]:
        error = value.get("error")
        if error:
            if isinstance(error, Mapping):
                detail = str(error.get("message") or error.get("code") or "model error")
            else:
                detail = str(error)
            raise SSEModelError(detail)

        result: list[dict[str, Any]] = []
        model = value.get("model")
        if model:
            self._model_id = str(model)

        usage = value.get("usage")
        if isinstance(usage, Mapping):
            self._usage.update(dict(usage))
            result.append({"kind": "usage", "usage": dict(usage)})

        choices = value.get("choices")
        if not isinstance(choices, list):
            return result
        for choice in choices:
            if not isinstance(choice, Mapping):
                continue
            reason = choice.get("finish_reason")
            if reason is not None:
                self._finish_reason = str(reason)
            delta = choice.get("delta")
            if not isinstance(delta, Mapping):
                delta = choice.get("message")
            if not isinstance(delta, Mapping):
                continue

            if self._capture_reasoning_content and "reasoning_content" in delta:
                raw_reasoning = delta.get("reasoning_content")
                if isinstance(raw_reasoning, str):
                    self._private_reasoning_seen = True
                    remaining_priv = self.max_reasoning_bytes - self._private_reasoning_bytes
                    if remaining_priv <= 0:
                        self._reasoning_truncated = True
                    else:
                        raw_bytes = _utf8_size(raw_reasoning)
                        if raw_bytes > remaining_priv:
                            self._reasoning_truncated = True
                            clipped_priv = raw_reasoning.encode("utf-8")[:remaining_priv].decode(
                                "utf-8", errors="ignore"
                            )
                            if clipped_priv:
                                self._private_reasoning_bytes += _utf8_size(clipped_priv)
                                self._private_reasoning_parts.append(clipped_priv)
                        else:
                            self._private_reasoning_bytes += raw_bytes
                            self._private_reasoning_parts.append(raw_reasoning)

            reasoning = _reasoning_content(delta, self.reasoning_fields)
            if reasoning:
                self._emit_bounded_reasoning(reasoning, result)

            text = _text_content(delta.get("content"))
            if text:
                if self._think_filter is not None:
                    for part_kind, part_text in self._think_filter.feed(text):
                        if part_kind == "reasoning":
                            self._emit_bounded_reasoning(part_text, result)
                        else:
                            self._emit_bounded_text(part_text, result)
                else:
                    self._emit_bounded_text(text, result)

            calls = delta.get("tool_calls")
            if isinstance(calls, list):
                for position, call in enumerate(calls):
                    if isinstance(call, Mapping):
                        result.extend(self._consume_tool_delta(call, position))

            # Older OpenAI-compatible gateways use function_call rather than
            # the indexed tool_calls array.  It still follows the same
            # complete-JSON rule and is kept on index zero.
            function_call = delta.get("function_call")
            if isinstance(function_call, Mapping):
                result.extend(self._consume_tool_delta(function_call, 0))
        return result

    def _new_tool_accumulator(self, index: int) -> _ToolAccumulator:
        state = _ToolAccumulator(index=index, order=self._next_order)
        self._next_order += 1
        self._tools[index] = state
        self._tool_list.append(state)
        return state

    def _consume_tool_delta(self, call: Mapping[str, Any], position: int) -> list[dict[str, Any]]:
        function = call.get("function")
        if not isinstance(function, Mapping):
            function = call
        raw_name = function.get("name")
        name = raw_name if isinstance(raw_name, str) else ""
        raw_index = call.get("index")
        if raw_index is None:
            index = position
        else:
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                raise ToolArgumentsError("tool call index is invalid", tool_name=name) from None

        raw_id = call.get("id", call.get("call_id"))
        call_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else ""
        incoming_frag = function.get("arguments", call.get("arguments"))
        has_frag = (
            bool(incoming_frag)
            if isinstance(incoming_frag, (Mapping, list))
            else (isinstance(incoming_frag, str) and bool(incoming_frag))
        )

        state: _ToolAccumulator | None = None
        preserve_existing_id = False
        current = self._tools.get(index)
        existing_by_id = self._tools_by_id.get(call_id) if call_id else None
        if (
            existing_by_id is not None
            and (raw_index is None or existing_by_id.index == index)
        ):
            # Guard against gateways reusing a dummy `id` (e.g. "call_0") for a
            # second complete tool call frame after the first call's JSON closed.
            prev_raw = existing_by_id.arguments.strip()
            is_new_call_reusing_id = False
            if name and prev_raw and isinstance(incoming_frag, (str, Mapping)):
                try:
                    prev_obj = json.loads(prev_raw, strict=False)
                except (TypeError, ValueError):
                    prev_obj = None
                frag_text = (
                    json.dumps(incoming_frag, ensure_ascii=False, separators=(",", ":"))
                    if isinstance(incoming_frag, Mapping)
                    else str(incoming_frag).strip()
                )
                if (
                    isinstance(prev_obj, Mapping)
                    and frag_text
                    and frag_text != prev_raw
                    and (existing_by_id.name != name or frag_text.startswith("{"))
                ):
                    is_new_call_reusing_id = True
            state = self._new_tool_accumulator(index) if is_new_call_reusing_id else existing_by_id
        elif current is None:
            state = self._new_tool_accumulator(index)
        elif call_id and current.call_id and current.call_id != call_id:
            # Parallel tool calls on vLLM/OneAPI/Qwen gateways often reuse
            # `index=0` (or omit `index`) while supplying a new `id`.
            # However, gateways may also send an empty flush/keepalive frame or
            # regenerate a fresh `id` mid-stream for argument continuations.
            if not name and not has_frag:
                return []
            if not name and current.name:
                prev_raw = current.arguments.strip()
                prev_complete = False
                if prev_raw:
                    try:
                        prev_complete = isinstance(json.loads(prev_raw, strict=False), Mapping)
                    except (TypeError, ValueError):
                        prev_complete = False
                if not prev_complete:
                    state = current
                    preserve_existing_id = True
                else:
                    state = self._new_tool_accumulator(index)
            else:
                state = self._new_tool_accumulator(index)
        elif name and current.name and current.name != name and current.arguments.strip():
            # Arguments for the previous call on this index already arrived;
            # a new function name starts a distinct sequential tool call.
            state = self._new_tool_accumulator(index)
        else:
            state = current

        if call_id and not preserve_existing_id:
            state.call_id = call_id
            self._tools_by_id[call_id] = state

        if name:
            if not state.name:
                state.name = name
            elif state.name != name:
                if name.startswith(state.name):
                    # Cumulative name updates (e.g. "read" -> "read_file") replace rather than concatenate.
                    state.name = name
                elif not state.arguments.strip():
                    # OpenAI-compatible gateways may stream `function.name` in token
                    # chunks before `arguments` starts (e.g. "query" + "_readonly").
                    state.name += name
                else:
                    # Arguments already arrived for the prior call; open a fresh slot
                    # rather than corrupting the previous tool name.
                    state = self._new_tool_accumulator(index)
                    state.name = name
                    if call_id:
                        state.call_id = call_id
                        self._tools_by_id[call_id] = state

        fragment = function.get("arguments", call.get("arguments"))
        if fragment is None:
            fragment = ""
        if isinstance(fragment, Mapping) or isinstance(fragment, list):
            # A fully decoded argument object is accepted for compatibility;
            # normal streaming fragments remain strings.
            fragment = json.dumps(fragment, ensure_ascii=False, separators=(",", ":"))
        elif not isinstance(fragment, str):
            raise ToolArgumentsError(
                "tool arguments fragment must be text", tool_name=state.name,
                argument_bytes=_utf8_size(state.arguments),
            )
        # Gateways/proxies occasionally replay the last complete tool frame.
        # Once the accumulated buffer is already one valid JSON object, an
        # identical full fragment is a duplicate frame rather than a second
        # argument.  Ignore that exact replay; any different trailing value
        # remains a protocol error at finalization.
        if fragment and state.arguments.strip():
            try:
                existing = json.loads(state.arguments, strict=False)
            except (TypeError, ValueError):
                existing = None
            if isinstance(existing, Mapping) and fragment.strip() == state.arguments.strip():
                fragment = ""
        argument_bytes = _utf8_size(state.arguments) + _utf8_size(fragment)
        if argument_bytes > self.max_tool_argument_bytes:
            self._argument_overflow = (state.name, argument_bytes)
            raise ToolArgumentsError(
                "tool arguments exceed the configured byte limit", tool_name=state.name,
                argument_bytes=argument_bytes, reason="tool_argument_bytes",
            )
        state.arguments += fragment
        return [{
            "kind": "tool_call_delta",
            "index": index,
            "call_id": state.call_id or None,
            "name": state.name or None,
            "arguments_delta": fragment,
        }]

    def finish(self) -> list[dict[str, Any]]:
        """Flush pending SSE bytes and mark the parser complete."""

        if self._finished:
            return []
        result: list[dict[str, Any]] = []
        if not self._done:
            for event in self.sse.finish():
                result.extend(self._consume_sse_event(event))
        else:
            # Still close the underlying decoder; late bytes are ignored at
            # the model layer but the UTF-8 state must be released.
            self.sse.finish()
        if self._think_filter is not None:
            for part_kind, part_text in self._think_filter.finish():
                if part_kind == "reasoning":
                    self._emit_bounded_reasoning(part_text, result)
                else:
                    self._emit_bounded_text(part_text, result)
        self._finished = True
        return result

    @staticmethod
    def _decode_tool_arguments(raw: str, call_label: str, *, allow_empty: bool = False) -> list[dict[str, Any]]:
        cleaned = raw.strip()
        if allow_empty and cleaned in {"", "null", '""'}:
            return [{}]
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
                cleaned = "\n".join(lines[1:-1]).strip()
        try:
            parsed = json.loads(cleaned, strict=False)
        except (TypeError, ValueError) as exc:
            # Handle concatenated JSON objects on a shared index (e.g. `{"a":1}{"b":2}`).
            decoder = json.JSONDecoder(strict=False)
            pos = 0
            objects: list[dict[str, Any]] = []
            while pos < len(cleaned):
                while pos < len(cleaned) and cleaned[pos].isspace():
                    pos += 1
                if pos >= len(cleaned):
                    break
                try:
                    obj, next_pos = decoder.raw_decode(cleaned, pos)
                except (TypeError, ValueError):
                    objects = []
                    break
                if not isinstance(obj, Mapping):
                    objects = []
                    break
                objects.append(dict(obj))
                pos = next_pos
            if len(objects) >= 2 and pos == len(cleaned):
                return objects
            raise ToolArgumentsError(
                f"tool arguments are incomplete or invalid for {call_label}"
            ) from exc
        if isinstance(parsed, str):
            inner = parsed.strip()
            try:
                parsed = json.loads(inner, strict=False)
            except (TypeError, ValueError) as exc:
                raise ToolArgumentsError(
                    f"tool arguments are incomplete or invalid for {call_label}"
                ) from exc
        if not isinstance(parsed, Mapping):
            raise ToolArgumentsError(f"tool arguments must be a JSON object for {call_label}")
        return [dict(parsed)]

    def finalize_tool_calls(self) -> tuple[dict[str, Any], ...]:
        """Validate and return complete tool calls in arrival order.

        No call is returned until all its accumulated argument text parses as
        one JSON object.  A malformed or incomplete call raises and returns no
        partially executable value.
        """

        calls: list[dict[str, Any]] = []
        if self._argument_overflow is not None:
            name, size = self._argument_overflow
            raise ToolArgumentsError("tool arguments exceed the configured byte limit", tool_name=name,
                                     argument_bytes=size, reason="tool_argument_bytes")
        allow_empty = self.finish_reason in {"tool_calls", "function_call", "stop"} or (
            self.done and self.finish_reason is None
        )
        from tools.llm_transport import is_dummy_tool_call_id, normalize_tool_call_id

        by_id: dict[str, str] = {}
        seen_raw_exact: dict[str, set[str]] = {}
        accumulators = self._tool_list if self._tool_list else sorted(self._tools.values(), key=lambda item: item.order)
        has_any_named_call = any(bool(item.name.strip()) for item in accumulators)
        for state in accumulators:
            clean_name = state.name.strip()
            raw = state.arguments.strip()
            if not clean_name and not raw:
                if not state.call_id or has_any_named_call:
                    # Drop empty gateway/vLLM stub frames (name="", arguments="") when
                    # at least one real tool call was streamed in the same batch.
                    continue
            argument_bytes = _utf8_size(state.arguments)
            if not clean_name:
                raise ToolArgumentsError(
                    "tool call is missing a name", argument_bytes=argument_bytes, reason="missing_tool_name",
                )
            raw_id = state.call_id.strip()
            # Re-scope dummy gateway IDs (e.g. "call_0") per turn so Turn 2
            # never collides with Turn 1 in AgentRunner's cross-turn call_cache.
            base_call_id, _synthesized = normalize_tool_call_id(
                raw_id, turn_prefix=self._generated_id_prefix, order=state.order,
            )
            try:
                arg_objects = self._decode_tool_arguments(raw, base_call_id, allow_empty=allow_empty)
            except ToolArgumentsError as exc:
                raise ToolArgumentsError(
                    "tool arguments are incomplete or invalid",
                    tool_name=clean_name, argument_bytes=argument_bytes,
                ) from exc
            for part_idx, arguments in enumerate(arg_objects):
                effective_id = base_call_id if part_idx == 0 else f"{base_call_id}_{part_idx + 1}"
                canonical = json.dumps(
                    {"name": clean_name, "arguments": dict(arguments)},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                if raw_id and is_dummy_tool_call_id(raw_id):
                    # Preserve intra-turn exact replay dedup for gateways that repeat dummy IDs.
                    seen_set = seen_raw_exact.setdefault(raw_id, set())
                    if canonical in seen_set:
                        continue
                    seen_set.add(canonical)
                previous = by_id.get(effective_id)
                if previous is not None:
                    if previous == canonical:
                        continue
                    effective_id = f"{effective_id}_{state.order + 1}"
                by_id[effective_id] = canonical
                calls.append({
                    "index": state.index,
                    "call_id": effective_id,
                    "name": clean_name,
                    "arguments": dict(arguments),
                })
        if calls and self.finish_reason in {"length", "max_tokens"}:
            raise ToolArgumentsError(
                "model ended at the output limit during a tool batch",
                tool_name=calls[0]["name"] if len(calls) == 1 else "",
                argument_bytes=self.tool_argument_bytes,
            )
        return tuple(calls)

    # Friendly aliases for adapter code that calls the operation ``finalize``.
    finalize = finalize_tool_calls


IncrementalModelParser = ModelStreamParser
OpenAIStreamParser = ModelStreamParser


__all__ = [
    "IncrementalModelParser",
    "IncrementalSSEDecoder",
    "ModelStreamParser",
    "OpenAIStreamParser",
    "SSEEvent",
    "SSEModelError",
    "SSEParser",
    "SSEProtocolError",
    "SseParser",
    "StreamingLimitError",
    "StreamingError",
    "ToolArgumentsError",
    "DEFAULT_MAX_REASONING_BYTES",
    "DEFAULT_MAX_TEXT_BYTES",
    "DEFAULT_MAX_TOOL_ARGUMENT_BYTES",
    "iter_sse_events",
]
