# -*- coding: utf-8 -*-
"""Unified incremental <think> tag stream filter shared by chat and Agent stacks."""
from __future__ import annotations


def _tag_suffix(text: str, *markers: str) -> str:
    lowered = text.lower()
    best = ""
    for marker in markers:
        needle = marker.lower()
        for size in range(min(len(needle) - 1, len(text)), 0, -1):
            if needle.startswith(lowered[-size:]):
                if size > len(best):
                    best = text[-size:]
                break
    return best


class ThinkTagStreamFilter:
    """Incrementally split inline ``<think>...</think>`` tags out of text deltas.

    Tracks nesting depth so nested ``<think>...<think>...</think>...</think>``
    blocks do not exit early on the inner closing tag. Partial tag prefixes at
    chunk boundaries are buffered until completed or flushed.
    """

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._buf = ""
        self._depth = 0
        self._unclosed_at_finish = False

    @property
    def in_thinking(self) -> bool:
        return self._depth > 0

    @property
    def had_unclosed_think(self) -> bool:
        return self._unclosed_at_finish

    def feed(self, text: str) -> list[tuple[str, str]]:
        self._buf += str(text or "")
        return self._drain(final=False)

    def finish(self) -> list[tuple[str, str]]:
        if self._depth > 0:
            self._unclosed_at_finish = True
        return self._drain(final=True)

    def _drain(self, *, final: bool) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        while self._buf:
            low = self._buf.lower()
            if self._depth > 0:
                next_open = low.find(self._OPEN)
                next_close = low.find(self._CLOSE)
                if next_open < 0 and next_close < 0:
                    if final:
                        out.append(("reasoning", self._buf))
                        self._buf = ""
                        break
                    hold = _tag_suffix(self._buf, self._OPEN, self._CLOSE)
                    emit = self._buf[:-len(hold)] if hold else self._buf
                    self._buf = hold
                    if emit:
                        out.append(("reasoning", emit))
                    break
                if next_open >= 0 and (next_close < 0 or next_open < next_close):
                    if next_open:
                        out.append(("reasoning", self._buf[:next_open]))
                    self._buf = self._buf[next_open + len(self._OPEN):]
                    self._depth += 1
                    continue
                if next_close:
                    out.append(("reasoning", self._buf[:next_close]))
                self._buf = self._buf[next_close + len(self._CLOSE):]
                self._depth = max(0, self._depth - 1)
                continue

            start = low.find(self._OPEN)
            if start < 0:
                if final:
                    out.append(("text", self._buf))
                    self._buf = ""
                    break
                hold = _tag_suffix(self._buf, self._OPEN)
                emit = self._buf[:-len(hold)] if hold else self._buf
                self._buf = hold
                if emit:
                    out.append(("text", emit))
                break
            if start:
                out.append(("text", self._buf[:start]))
            self._buf = self._buf[start + len(self._OPEN):]
            self._depth = 1
        return out


def strip_think_blocks(text: str) -> tuple[str, str, bool]:
    """Return ``(visible_text, reasoning_text, had_unclosed_think)`` for complete text."""
    raw = str(text or "")
    if "<think" not in raw.lower() and "</think" not in raw.lower():
        return raw, "", False
    flt = ThinkTagStreamFilter()
    visible_parts: list[str] = []
    reasoning_parts: list[str] = []
    for kind, part in (*flt.feed(raw), *flt.finish()):
        if kind == "reasoning":
            reasoning_parts.append(part)
        else:
            visible_parts.append(part)
    visible = "".join(visible_parts)
    if "</think>" in visible.lower():
        import re

        visible = re.sub(r"</think>", "", visible, flags=re.IGNORECASE)
    return visible, "".join(reasoning_parts), flt.had_unclosed_think
