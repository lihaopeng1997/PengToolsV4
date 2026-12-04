# -*- coding: utf-8 -*-
"""Opt-in, redaction-first turn trajectory recording for offline troubleshooting & replay.

Recording is OFF by default. When explicitly enabled by the user or a test,
each turn is sanitized through ``tools.security_redaction`` and appended as
JSONL under ``data/ai_local/trajectories/`` with strict rolling file/byte quotas.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import hashlib
import json
import os
import re
from typing import Any

from tools.security_redaction import is_sensitive_name, redact_sensitive_text

DEFAULT_TRAJECTORY_MAX_FILES = 30
DEFAULT_TRAJECTORY_MAX_BYTES = 20 * 1024 * 1024
_MAX_STRING_FIELD_CHARS = 2000
_IPV4_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b')
_URL_HOST_RE = re.compile(r'([a-z][a-z0-9+.-]*://)([^/\s]+)', re.IGNORECASE)


def _default_trajectory_dir() -> str:
    try:
        from config import CONFIG_DIR
        return os.path.join(CONFIG_DIR, 'ai_local', 'trajectories')
    except Exception:
        return os.path.join(os.getcwd(), 'data', 'ai_local', 'trajectories')


def is_trajectory_recording_enabled(cfg: Mapping[str, Any] | None = None) -> bool:
    """Recording is strictly opt-in and defaults to False."""
    if not isinstance(cfg, Mapping):
        return False
    return cfg.get('agent_debug_trajectory') is True


def sanitize_trajectory_text(text: str, *, max_chars: int = _MAX_STRING_FIELD_CHARS) -> str:
    """Redact credentials, tokens, URLs, and IP addresses from a trajectory string."""
    cleaned = redact_sensitive_text(str(text or ''))
    cleaned = _URL_HOST_RE.sub(r'\1[REDACTED_HOST]', cleaned)
    cleaned = _IPV4_RE.sub('[REDACTED_IP]', cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + '…[truncated]'
    return cleaned


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return '[max_depth]'
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_trajectory_text(value)
    if isinstance(value, Mapping):
        return {
            str(k)[:128]: ('***' if is_sensitive_name(k) else _sanitize_value(v, depth=depth + 1))
            for k, v in list(value.items())[:60]
        }
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [_sanitize_value(item, depth=depth + 1) for item in list(value)[:60]]
    return sanitize_trajectory_text(repr(value), max_chars=256)


@dataclass(frozen=True)
class TurnTrajectory:
    """Structured, sanitized per-turn execution snapshot."""

    run_id_hash: str
    turn_index: int
    protocol_mode: str
    prompt_sha256: str
    token_estimate: int
    sanitized_sse_frames: tuple[dict[str, Any], ...]
    parsed_tool_calls: tuple[dict[str, Any], ...]
    tool_results_meta: tuple[dict[str, Any], ...]
    hook_decisions: tuple[str, ...]
    finish_reason: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload['sanitized_sse_frames'] = list(self.sanitized_sse_frames)
        payload['parsed_tool_calls'] = list(self.parsed_tool_calls)
        payload['tool_results_meta'] = list(self.tool_results_meta)
        payload['hook_decisions'] = list(self.hook_decisions)
        return payload


def build_turn_trajectory(
    *,
    run_id: str,
    turn_index: int,
    protocol_mode: str,
    system_prompt: str,
    token_estimate: int,
    sse_frames: Sequence[Mapping[str, Any]] = (),
    parsed_tool_calls: Sequence[Mapping[str, Any]] = (),
    tool_results_meta: Sequence[Mapping[str, Any]] = (),
    hook_decisions: Sequence[str] = (),
    finish_reason: str = '',
) -> TurnTrajectory:
    """Create a fully sanitized :class:`TurnTrajectory` record."""
    run_hash = hashlib.sha256(str(run_id or '').encode('utf-8')).hexdigest()[:16]
    prompt_hash = hashlib.sha256(str(system_prompt or '').encode('utf-8')).hexdigest()
    safe_frames = tuple(
        _sanitize_value(dict(frame))
        for frame in list(sse_frames)[:200]
        if isinstance(frame, Mapping)
    )
    safe_calls = tuple(
        _sanitize_value(dict(call))
        for call in list(parsed_tool_calls)[:40]
        if isinstance(call, Mapping)
    )
    safe_results = tuple(
        _sanitize_value(dict(res))
        for res in list(tool_results_meta)[:40]
        if isinstance(res, Mapping)
    )
    safe_hooks = tuple(sanitize_trajectory_text(str(item), max_chars=256) for item in list(hook_decisions)[:40])
    return TurnTrajectory(
        run_id_hash=run_hash,
        turn_index=int(turn_index),
        protocol_mode=str(protocol_mode or 'unknown')[:64],
        prompt_sha256=prompt_hash,
        token_estimate=max(0, int(token_estimate or 0)),
        sanitized_sse_frames=safe_frames,
        parsed_tool_calls=safe_calls,
        tool_results_meta=safe_results,
        hook_decisions=safe_hooks,
        finish_reason=str(finish_reason or '')[:64],
    )


class TrajectoryRecorder:
    """Opt-in JSONL writer for sanitized turn trajectories with rolling retention quota."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        root_dir: str | os.PathLike[str] | None = None,
        max_files: int = DEFAULT_TRAJECTORY_MAX_FILES,
        max_total_bytes: int = DEFAULT_TRAJECTORY_MAX_BYTES,
    ) -> None:
        self.enabled = bool(enabled)
        self.root_dir = os.fspath(root_dir) if root_dir is not None else _default_trajectory_dir()
        self.max_files = max(1, int(max_files))
        self.max_total_bytes = max(1024, int(max_total_bytes))
        self.recorded_turns: list[TurnTrajectory] = []

    def record_turn(self, trajectory: TurnTrajectory) -> str | None:
        """Append one sanitized TurnTrajectory JSONL line; no-op when disabled."""
        if not self.enabled:
            return None
        self.recorded_turns.append(trajectory)
        os.makedirs(self.root_dir, exist_ok=True)
        safe_name = re.sub(r'[^A-Za-z0-9_-]', '', trajectory.run_id_hash) or 'run'
        target = os.path.join(self.root_dir, f'{safe_name}.jsonl')
        line = json.dumps(trajectory.to_dict(), ensure_ascii=False, separators=(',', ':')) + '\n'
        with open(target, 'a', encoding='utf-8') as stream:
            stream.write(line)
        self._enforce_quota(keep_path=target)
        return target

    def _enforce_quota(self, *, keep_path: str = '') -> None:
        try:
            entries: list[tuple[float, int, str]] = []
            for name in os.listdir(self.root_dir):
                if not name.endswith('.jsonl'):
                    continue
                full = os.path.join(self.root_dir, name)
                if not os.path.isfile(full):
                    continue
                st = os.stat(full)
                entries.append((st.st_mtime, st.st_size, full))
        except OSError:
            return
        entries.sort(key=lambda item: item[0])
        total_bytes = sum(item[1] for item in entries)
        keep_norm = os.path.normcase(os.path.abspath(keep_path)) if keep_path else ''
        while entries and (len(entries) > self.max_files or total_bytes > self.max_total_bytes):
            _mtime, size, path = entries.pop(0)
            if keep_norm and os.path.normcase(os.path.abspath(path)) == keep_norm:
                continue
            try:
                os.remove(path)
                total_bytes = max(0, total_bytes - size)
            except OSError:
                continue


def load_trajectory_jsonl(path: str | os.PathLike[str]) -> list[TurnTrajectory]:
    """Read back a saved trajectory JSONL file."""
    turns: list[TurnTrajectory] = []
    with open(path, 'r', encoding='utf-8') as stream:
        for line in stream:
            text = line.strip()
            if not text:
                continue
            raw = json.loads(text)
            turns.append(
                TurnTrajectory(
                    run_id_hash=str(raw.get('run_id_hash') or ''),
                    turn_index=int(raw.get('turn_index') or 0),
                    protocol_mode=str(raw.get('protocol_mode') or ''),
                    prompt_sha256=str(raw.get('prompt_sha256') or ''),
                    token_estimate=int(raw.get('token_estimate') or 0),
                    sanitized_sse_frames=tuple(raw.get('sanitized_sse_frames') or ()),
                    parsed_tool_calls=tuple(raw.get('parsed_tool_calls') or ()),
                    tool_results_meta=tuple(raw.get('tool_results_meta') or ()),
                    hook_decisions=tuple(raw.get('hook_decisions') or ()),
                    finish_reason=str(raw.get('finish_reason') or ''),
                )
            )
    return turns
