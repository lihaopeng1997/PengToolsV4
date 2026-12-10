# -*- coding: utf-8 -*-
"""Backward-compatible Facade for the modularized programming workbench host.

All implementations now live in :mod:`tools.workbench`; this module preserves
every historical import path without changing public contracts.
"""

from __future__ import annotations

from tools.workbench.checkpoint import (
    MAX_CHECKPOINT_RUN_BYTES,
    PathGrantMap,
    RollbackReport,
    ShadowCheckpointManager,
)
from tools.workbench.edit_engine import (
    EditAttemptResult,
    EditMatchStage,
    MultiEditAttemptResult,
    _count_occurrences,
    _replace_in_source_text,
    apply_multi_edit,
    apply_single_edit,
)
from tools.workbench.prompt_builder import (
    KNOWN_TOOL_NAMES,
    TOOL_ALLOWED_ARGS,
    TOOL_SCHEMAS,
    _SUBMIT_PLAN_SCHEMA,
    _TextToolCallRecovery,
    _WORKBENCH_MUTATING_TOOLS,
    _WORKBENCH_READ_ONLY_TOOLS,
    _accept_known_tool,
    _balanced_json_object,
    _coerce_tool_args,
    _flatten_tool_payloads,
    _looks_like_tool_call,
    _recover_marked_tool_calls,
    build_tool_system_prompt,
    normalize_tool_call,
    parse_tool_calls,
    recover_text_tool_calls,
)
from tools.workbench.runtime import (
    ProgrammingToolRegistry,
    WorkbenchHooks,
    _MultimodalImageAdapter,
    _compact_tool_result,
    _context_budget_progress_json,
    _redact_tool_value,
    _safe_status_text,
    execute_tool,
    run_agent_loop,
)
from tools.workbench.sandbox import (
    DOCUMENT_EXTENSIONS,
    IGNORED_DIR_NAMES,
    IMAGE_EXTENSIONS,
    INVALID_TOOL_ARGUMENTS,
    MAX_CONTEXT_INPUT_ESTIMATE,
    MAX_FILE_SIZE,
    MAX_IMAGE_FILE_SIZE,
    MAX_INLINE_IMAGE_DATA_URL_BYTES,
    MAX_PUBLIC_REQUEST_BYTE_LIMIT,
    MAX_READ_FILE_CHARS,
    MAX_RUN_INPUT_CHARS,
    MAX_RUN_SECONDS,
    MAX_TOOL_CALLS,
    MAX_TOOL_ROUNDS,
    MAX_VISION_ATTACHMENTS_PER_TURN,
    MAX_VISION_ATTACHMENT_BYTES,
    MAX_VISION_TOTAL_BYTES,
    MAX_VISION_WIRE_RAW_BYTES,
    SENSITIVE_FILE_PATTERNS,
    TOOL_ID_PREFIX,
    UNKNOWN_TOOL,
    WHITELIST_EXTENSIONS,
    _BUDGET_NEXT_STEP,
    _BUDGET_REASON_TEXT,
    _RAW_SOURCE_TOOLS,
    _SENSITIVE_SAFE_TEMPLATES,
    _WORKSPACE_FILE_CHANGES,
    _commit_file_bytes,
    _encode_text_for_format,
    _file_fingerprint,
    _is_sensitive_credential_file,
    _is_within_workspace,
    _new_id,
    _newline_sequence,
    _normalize_newlines,
    _normalize_workspace_relative_path,
    _now,
    _publish_staged_file,
    _resolve_workspace_python,
    _run_cancelable_subprocess,
    space_or_root,
    validate_path,
)
from tools.workbench.tools_exec import (
    _PYTEST_SAFE_EXACT_FLAGS,
    _PYTEST_SAFE_INT_PREFIXES,
    _run_svn_impl,
    _run_test_impl,
)
from tools.workbench.tools_fs import (
    _delete_file_impl,
    _edit_file_impl,
    _find_files_impl,
    _list_dir_impl,
    _multi_edit_impl,
    _read_complete_file_impl,
    _read_file_impl,
    _search_code_impl,
    _write_file_impl,
)
from tools.workbench.tools_media import (
    _create_ppt_impl,
    _detect_image_mime,
    _read_image_impl,
    encode_image_data_url,
    has_valid_image_signature,
    inspect_image_metadata,
    resolve_vision_image_path,
)
from tools.workbench.verifiers import (
    _HtmlDocumentCheck,
    _check_html_delivery,
    _html_delivery_request,
)

__all__ = [
    'DOCUMENT_EXTENSIONS', 'EditAttemptResult', 'EditMatchStage', 'IGNORED_DIR_NAMES',
    'IMAGE_EXTENSIONS', 'INVALID_TOOL_ARGUMENTS', 'KNOWN_TOOL_NAMES', 'MAX_CHECKPOINT_RUN_BYTES',
    'MAX_CONTEXT_INPUT_ESTIMATE', 'MAX_FILE_SIZE', 'MAX_IMAGE_FILE_SIZE',
    'MAX_INLINE_IMAGE_DATA_URL_BYTES', 'MAX_PUBLIC_REQUEST_BYTE_LIMIT', 'MAX_READ_FILE_CHARS',
    'MAX_RUN_INPUT_CHARS', 'MAX_RUN_SECONDS', 'MAX_TOOL_CALLS', 'MAX_TOOL_ROUNDS',
    'MAX_VISION_ATTACHMENTS_PER_TURN', 'MAX_VISION_ATTACHMENT_BYTES', 'MAX_VISION_TOTAL_BYTES',
    'MAX_VISION_WIRE_RAW_BYTES', 'MultiEditAttemptResult',
    'PathGrantMap', 'ProgrammingToolRegistry', 'RollbackReport', 'SENSITIVE_FILE_PATTERNS',
    'ShadowCheckpointManager', 'TOOL_ALLOWED_ARGS', 'TOOL_ID_PREFIX', 'TOOL_SCHEMAS',
    'UNKNOWN_TOOL', 'WHITELIST_EXTENSIONS', 'WorkbenchHooks', 'apply_multi_edit',
    'apply_single_edit', 'build_tool_system_prompt', 'encode_image_data_url', 'execute_tool',
    'has_valid_image_signature', 'inspect_image_metadata', 'normalize_tool_call', 'parse_tool_calls',
    'recover_text_tool_calls', 'resolve_vision_image_path', 'run_agent_loop', 'space_or_root', 'validate_path',
]
