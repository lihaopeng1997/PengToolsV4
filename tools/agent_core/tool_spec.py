"""Declarative tool metadata and base registry shared across Agent hosts.

This module intentionally stays domain-neutral: hosts register their own
``ToolSpec`` declarations and handlers, while the shared runner can inspect
risk levels, repeatability, and query-budget semantics without hard-coding
domain names or tool-name strings.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .contracts import CancellationToken, RunContext, ToolCall, ToolResult


class RiskLevel(str, Enum):
    """Coarse side-effect classification for a declared tool."""

    READ_ONLY = "read_only"
    WRITE = "write"
    DESTRUCTIVE = "destructive"
    CONTROL = "control"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Declarative specification for one host-owned tool."""

    name: str
    description: str
    parameters: Mapping[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    risk_level: RiskLevel = RiskLevel.READ_ONLY
    repeatable: bool = False
    is_query: bool = False
    requires_approval: bool = False
    aliases: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        clean_name = str(self.name or "").strip()
        if not clean_name:
            raise ValueError("ToolSpec.name must be non-empty")
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "description", str(self.description or ""))
        object.__setattr__(self, "parameters", dict(self.parameters or {"type": "object", "properties": {}}))
        object.__setattr__(self, "risk_level", RiskLevel(self.risk_level))
        object.__setattr__(self, "aliases", tuple(str(a).strip() for a in self.aliases if str(a or "").strip()))
        object.__setattr__(self, "tags", tuple(str(t).strip() for t in self.tags if str(t or "").strip()))

    @property
    def is_read_only(self) -> bool:
        return self.risk_level is RiskLevel.READ_ONLY

    @property
    def is_mutating(self) -> bool:
        return self.risk_level in {RiskLevel.WRITE, RiskLevel.DESTRUCTIVE}

    def to_openai_definition(self) -> dict[str, Any]:
        """Serialize into the standard OpenAI function-tool wire envelope."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }


ToolHandler = Callable[[ToolCall, RunContext, CancellationToken], ToolResult]


class DeclarativeToolRegistry:
    """Closed, pure-Python tool registry driven by :class:`ToolSpec` entries."""

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._handlers: dict[str, ToolHandler] = {}
        self._order: list[str] = []

    def register(self, spec: ToolSpec, handler: ToolHandler) -> None:
        if not isinstance(spec, ToolSpec):
            raise TypeError("spec must be a ToolSpec")
        if not callable(handler):
            raise TypeError("handler must be callable")
        if spec.name not in self._specs:
            self._order.append(spec.name)
        self._specs[spec.name] = spec
        self._handlers[spec.name] = handler

    def unregister(self, name: str) -> None:
        clean = str(name or "").strip()
        self._specs.pop(clean, None)
        self._handlers.pop(clean, None)
        if clean in self._order:
            self._order.remove(clean)

    def spec_for(self, name: str) -> ToolSpec | None:
        return self._specs.get(str(name or "").strip())

    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(self._specs[name] for name in self._order if name in self._specs)

    def definitions(
        self,
        *,
        allowed_risks: Collection[RiskLevel] | None = None,
        excluded_names: Collection[str] | None = None,
    ) -> tuple[dict[str, Any], ...]:
        risk_set = set(allowed_risks) if allowed_risks is not None else None
        excluded = set(excluded_names or ())
        out: list[dict[str, Any]] = []
        for name in self._order:
            if name in excluded:
                continue
            spec = self._specs.get(name)
            if spec is None:
                continue
            if risk_set is not None and spec.risk_level not in risk_set:
                continue
            out.append(spec.to_openai_definition())
        return tuple(out)

    def is_repeatable(self, call: ToolCall) -> bool:
        spec = self.spec_for(call.name)
        return bool(spec.repeatable) if spec is not None else False

    def is_query(self, call: ToolCall) -> bool:
        spec = self.spec_for(call.name)
        return bool(spec.is_query) if spec is not None else False

    def is_read_only(self, name: str) -> bool:
        spec = self.spec_for(name)
        return bool(spec.is_read_only) if spec is not None else False

    def execute(
        self,
        call: ToolCall,
        *,
        context: RunContext,
        cancellation: CancellationToken,
    ) -> ToolResult:
        handler = self._handlers.get(call.name)
        if handler is None:
            return ToolResult(ok=False, code="UNKNOWN_TOOL", data={"message": f"未知工具：{call.name}"})
        if cancellation.is_cancelled():
            return ToolResult(ok=False, code="CANCELLED", data={"message": "任务已取消"})
        raw = handler(call, context, cancellation)
        return ToolResult.from_value(raw)


__all__ = [
    "DeclarativeToolRegistry",
    "RiskLevel",
    "ToolHandler",
    "ToolSpec",
]
