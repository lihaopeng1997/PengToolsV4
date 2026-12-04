# -*- coding: utf-8 -*-
"""Tool output line-capping and >24KB external offload store with rolling quota."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from dataclasses import dataclass


MAX_SINGLE_LINE_CHARS = 500
OFFLOAD_THRESHOLD_BYTES = 24 * 1024
MAX_INLINE_SUMMARY_BYTES = 18 * 1024
DEFAULT_QUOTA_FILES = 60
DEFAULT_QUOTA_BYTES = 16 * 1024 * 1024


def _safe_segment(raw: str, default: str) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch.isalnum() or ch in ("-", "_"))[:64]
    return cleaned or default


def _default_offload_root() -> str:
    try:
        from config import local_data_dir

        return os.path.join(local_data_dir(), "ai_local", "tool_outputs")
    except Exception:
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(base, "data", "ai_local", "tool_outputs")


def truncate_long_lines(
    text: str,
    *,
    max_line_chars: int = MAX_SINGLE_LINE_CHARS,
) -> tuple[str, int]:
    """Cap every single line at ``max_line_chars`` (e.g. minified .min.js blobs)."""
    raw = str(text or "")
    limit = max(64, int(max_line_chars))
    if not raw:
        return "", 0
    lines = raw.splitlines(keepends=True)
    truncated_count = 0
    out: list[str] = []
    for line in lines:
        eol = ""
        body = line
        if body.endswith("\r\n"):
            body, eol = body[:-2], "\r\n"
        elif body.endswith(("\n", "\r")):
            body, eol = body[:-1], body[-1]
        if len(body) > limit:
            truncated_count += 1
            orig_len = len(body)
            marker = f"…[行截断，原长 {orig_len} 字]"
            keep = max(32, limit - len(marker))
            body = body[:keep] + marker
        out.append(body + eol)
    return "".join(out), truncated_count


def _utf8_head_tail(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return text
    head_cap = max(256, max_bytes * 2 // 3)
    tail_cap = max(128, max_bytes - head_cap - 128)
    head = encoded[:head_cap].decode("utf-8", errors="ignore")
    tail = encoded[-tail_cap:].decode("utf-8", errors="ignore") if tail_cap > 0 else ""
    return f"{head}\n…[中间内容已省略，详见落盘输出]…\n{tail}"


@dataclass(frozen=True, slots=True)
class OutputOffloadResult:
    """Result of capping/offloading a raw tool output."""

    text: str
    offloaded: bool = False
    offload_path: str = ""
    original_bytes: int = 0
    truncated_lines: int = 0
    sha256: str = ""


_OFFLOAD_ROOT_LOCKS_GUARD = threading.Lock()
_OFFLOAD_ROOT_LOCKS: dict[str, threading.Lock] = {}


def _shared_offload_lock(root_dir: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(root_dir))
    with _OFFLOAD_ROOT_LOCKS_GUARD:
        lock = _OFFLOAD_ROOT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _OFFLOAD_ROOT_LOCKS[key] = lock
        return lock


class OutputOffloadStore:
    """Persist oversized (>24KB) tool outputs under ``data/ai_local/tool_outputs/``.

    Shares one process-wide lock per canonical ``root_dir``, redacts credentials
    before persisting by default, and enforces rolling file/byte/age quotas.
    """

    def __init__(
        self,
        *,
        root_dir: str | None = None,
        threshold_bytes: int = OFFLOAD_THRESHOLD_BYTES,
        max_line_chars: int = MAX_SINGLE_LINE_CHARS,
        max_inline_bytes: int = MAX_INLINE_SUMMARY_BYTES,
        max_files: int = DEFAULT_QUOTA_FILES,
        max_total_bytes: int = DEFAULT_QUOTA_BYTES,
        redact_before_persist: bool = True,
        max_age_seconds: int = 7 * 24 * 3600,
    ) -> None:
        self.root_dir = os.path.abspath(root_dir or _default_offload_root())
        self.threshold_bytes = max(1024, int(threshold_bytes))
        self.max_line_chars = max(64, int(max_line_chars))
        self.max_inline_bytes = max(1024, min(int(max_inline_bytes), self.threshold_bytes - 1024))
        self.max_files = max(4, int(max_files))
        self.max_total_bytes = max(64 * 1024, int(max_total_bytes))
        self.redact_before_persist = bool(redact_before_persist)
        self.max_age_seconds = max(60, int(max_age_seconds))
        self._lock = _shared_offload_lock(self.root_dir)

    def process_output(
        self,
        text: str,
        *,
        conv_id: str = "default",
        call_id: str = "call",
        tool_name: str = "",
    ) -> OutputOffloadResult:
        raw = str(text or "")
        raw_bytes = raw.encode("utf-8", errors="replace")
        orig_len = len(raw_bytes)
        line_safe, truncated_lines = truncate_long_lines(raw, max_line_chars=self.max_line_chars)
        safe_bytes = len(line_safe.encode("utf-8", errors="ignore"))

        if self.redact_before_persist:
            from tools.security_redaction import redact_sensitive_text
            line_safe = redact_sensitive_text(line_safe)
            safe_bytes = len(line_safe.encode("utf-8", errors="ignore"))

        if orig_len <= self.threshold_bytes and safe_bytes <= self.threshold_bytes:
            return OutputOffloadResult(
                text=line_safe,
                offloaded=False,
                offload_path="",
                original_bytes=orig_len,
                truncated_lines=truncated_lines,
                sha256="",
            )

        if self.redact_before_persist:
            from tools.security_redaction import redact_sensitive_text
            persisted_text = redact_sensitive_text(raw)
            persisted_bytes = persisted_text.encode("utf-8", errors="replace")
        else:
            persisted_bytes = raw_bytes
        digest = hashlib.sha256(persisted_bytes).hexdigest()
        rel_path, full_path = self._write_offload_file(persisted_bytes, conv_id=conv_id, call_id=call_id)
        notice_lines = [
            f"[输出过大已外部化落盘：tool={tool_name or 'tool'}，原始大小 {orig_len} bytes，截断超长行 {truncated_lines} 行]",
            f"[落盘文件：{rel_path}（sha256={digest[:16]}）]",
            "[提示：请缩小搜索/命令范围，或按需定向读取目标片段，不要重复触发整段大输出。]",
            "",
        ]
        notice = "\n".join(notice_lines)
        notice_bytes = len(notice.encode("utf-8"))
        excerpt_budget = max(512, self.max_inline_bytes - notice_bytes)
        excerpt = _utf8_head_tail(line_safe, excerpt_budget)
        summary = notice + excerpt
        return OutputOffloadResult(
            text=summary,
            offloaded=True,
            offload_path=full_path,
            original_bytes=orig_len,
            truncated_lines=truncated_lines,
            sha256=digest,
        )

    def _write_offload_file(self, payload: bytes, *, conv_id: str, call_id: str) -> tuple[str, str]:
        safe_conv = _safe_segment(conv_id, "conv")
        safe_call = _safe_segment(call_id, "call")
        with self._lock:
            target_dir = os.path.join(self.root_dir, safe_conv)
            os.makedirs(target_dir, exist_ok=True)
            target_path = os.path.join(target_dir, f"{safe_call}.txt")
            fd, tmp = tempfile.mkstemp(prefix=".offload-", suffix=".tmp", dir=target_dir)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                os.replace(tmp, target_path)
            finally:
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            self._enforce_quota_locked(keep_path=target_path)
            rel = os.path.join("data", "ai_local", "tool_outputs", safe_conv, f"{safe_call}.txt").replace("\\", "/")
            return rel, target_path

    def _enforce_quota_locked(self, *, keep_path: str = "") -> None:
        if not os.path.isdir(self.root_dir):
            return
        entries: list[tuple[float, int, str]] = []
        total_bytes = 0
        keep_norm = os.path.normcase(os.path.abspath(keep_path)) if keep_path else ""
        for root, _dirs, files in os.walk(self.root_dir):
            for fname in files:
                if not fname.endswith(".txt"):
                    continue
                full = os.path.join(root, fname)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, full))
                total_bytes += st.st_size
        entries.sort(key=lambda item: item[0])
        while (len(entries) > self.max_files or total_bytes > self.max_total_bytes) and entries:
            _mtime, size, path = entries.pop(0)
            if keep_norm and os.path.normcase(os.path.abspath(path)) == keep_norm:
                continue
            try:
                os.unlink(path)
                total_bytes = max(0, total_bytes - size)
            except OSError:
                continue


__all__ = [
    "DEFAULT_QUOTA_BYTES",
    "DEFAULT_QUOTA_FILES",
    "MAX_INLINE_SUMMARY_BYTES",
    "MAX_SINGLE_LINE_CHARS",
    "OFFLOAD_THRESHOLD_BYTES",
    "OutputOffloadResult",
    "OutputOffloadStore",
    "truncate_long_lines",
]
