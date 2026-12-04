"""Shared, UI-independent Agent execution primitives."""

from .approval import (
    ApprovalDecision,
    ApprovalDecisionKind,
    ApprovalFuture,
    ApprovalPolicy,
    ApprovalRequest,
    CallbackApprovalPolicy,
)
from .budget import AgentBudget, Budget, BudgetExceeded, BudgetExhausted, BudgetLimits, BudgetSnapshot
from .contracts import (
    AgentEvent,
    AgentEventEmitter,
    AgentEventType,
    AgentRunResult,
    AgentStatus,
    AgentTurn,
    AgentTurnRequest,
    CancellationToken,
    ModelAdapter as ModelAdapterProtocol,
    ModelDelta,
    RunContext,
    ToolCall,
    ToolRegistry,
    ToolResult,
    stable_json,
)
from .deadline import RunDeadlineToken
from .hooks import (
    BeforeTurnOutcome,
    DefaultHarnessHooks,
    HarnessHooks,
    HookDecision,
    LegacyCallbackHookAdapter,
    NoToolDecision,
    PostToolAction,
    TurnLoopSnapshot,
    VerifyOutcome,
    unfinished_work_announcement,
)
from .tool_spec import DeclarativeToolRegistry, RiskLevel, ToolHandler, ToolSpec
from .host_model_adapter import AgentHostModelAdapter, AgentModelHostAdapter, HostModelAdapter
from .history import tail_complete_history
from .model_adapter import (
    ModelAdapter as StreamingModelAdapter,
    ModelAdapterError,
    ModelCancelled,
    ModelDeadlineExceeded,
    ModelLimitExceeded,
    ModelProtocolError,
    ModelTransportError,
    StreamingTransport,
    UrlLibStreamingTransport,
)
from .model_config import (
    AgentModelCapability,
    AgentModelConfigError,
    AgentModelSnapshot,
    build_agent_model_snapshot,
    load_agent_model_profile,
    load_agent_model_snapshot,
)
from .output_offload import (
    DEFAULT_QUOTA_BYTES,
    DEFAULT_QUOTA_FILES,
    MAX_INLINE_SUMMARY_BYTES,
    MAX_SINGLE_LINE_CHARS,
    OFFLOAD_THRESHOLD_BYTES,
    OutputOffloadResult,
    OutputOffloadStore,
    truncate_long_lines,
)
from .runner import AgentRunner, run_agent
from .token_estimator import WeightedCharTokenEstimator
from .trajectory import (
    DEFAULT_TRAJECTORY_MAX_BYTES,
    DEFAULT_TRAJECTORY_MAX_FILES,
    TrajectoryRecorder,
    TurnTrajectory,
    build_turn_trajectory,
    is_trajectory_recording_enabled,
    load_trajectory_jsonl,
    sanitize_trajectory_text,
)
from .streaming import (
    IncrementalModelParser,
    IncrementalSSEDecoder,
    ModelStreamParser,
    OpenAIStreamParser,
    SSEEvent,
    SSEParser,
    SSEProtocolError,
    StreamingError,
    ToolArgumentsError,
    iter_sse_events,
)

# ``ModelAdapter`` names the structural protocol used for injected fakes and
# hosts. ``StreamingModelAdapter`` names the concrete OpenAI-compatible SSE
# implementation; selected-config hosts normally use ``AgentModelHostAdapter``.
ModelAdapter = ModelAdapterProtocol

__all__ = [
    "AgentBudget", "AgentEvent", "AgentEventEmitter", "AgentEventType", "AgentHostModelAdapter",
    "AgentModelCapability", "AgentModelConfigError", "AgentModelHostAdapter", "AgentModelSnapshot",
    "AgentRunResult", "AgentRunner", "AgentStatus", "AgentTurn", "AgentTurnRequest",
    "ApprovalDecision", "ApprovalDecisionKind", "ApprovalFuture", "ApprovalPolicy", "ApprovalRequest",
    "BeforeTurnOutcome", "Budget", "BudgetExceeded", "BudgetExhausted", "BudgetLimits", "BudgetSnapshot",
    "CallbackApprovalPolicy", "CancellationToken", "DeclarativeToolRegistry", "DefaultHarnessHooks",
    "HarnessHooks", "HookDecision", "HostModelAdapter", "IncrementalModelParser", "IncrementalSSEDecoder",
    "LegacyCallbackHookAdapter", "ModelAdapter", "ModelAdapterProtocol",
    "ModelAdapterError", "ModelCancelled", "ModelDeadlineExceeded", "ModelDelta", "ModelLimitExceeded",
    "ModelProtocolError", "ModelStreamParser", "ModelTransportError", "NoToolDecision",
    "OutputOffloadResult", "OutputOffloadStore", "OFFLOAD_THRESHOLD_BYTES", "MAX_SINGLE_LINE_CHARS",
    "MAX_INLINE_SUMMARY_BYTES", "DEFAULT_QUOTA_FILES", "DEFAULT_QUOTA_BYTES",
    "OpenAIStreamParser", "PostToolAction", "RiskLevel", "RunContext", "RunDeadlineToken",
    "SSEEvent", "SSEParser", "SSEProtocolError", "StreamingError", "StreamingTransport", "ToolArgumentsError",
    "StreamingModelAdapter", "ToolCall", "ToolHandler", "ToolRegistry", "ToolResult", "ToolSpec",
    "TurnLoopSnapshot", "TurnTrajectory", "TrajectoryRecorder", "UrlLibStreamingTransport",
    "VerifyOutcome", "WeightedCharTokenEstimator",
    "DEFAULT_TRAJECTORY_MAX_BYTES", "DEFAULT_TRAJECTORY_MAX_FILES",
    "build_agent_model_snapshot", "build_turn_trajectory", "is_trajectory_recording_enabled",
    "iter_sse_events", "load_agent_model_profile", "load_agent_model_snapshot",
    "load_trajectory_jsonl", "run_agent", "sanitize_trajectory_text",
    "stable_json", "tail_complete_history", "truncate_long_lines", "unfinished_work_announcement",
]
