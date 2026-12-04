# -*- coding: utf-8 -*-
"""Windows-safe cancelable HTTP stream primitives and retry backoff helpers."""
from __future__ import annotations

import random
import socket
import time
from typing import Any


def extract_response_socket(response: Any) -> Any:
    """Best-effort extraction of the underlying raw socket from an HTTPResponse."""
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    return getattr(raw, "_sock", None) or getattr(fp, "_sock", None)


def force_close_http_response(response: Any) -> bool:
    """Wake a blocked ``urllib`` / ``http.client`` stream read immediately on Windows.

    Calling ``response.close()`` directly while a reader thread sits inside
    ``BufferedReader.read()`` contends on the buffer lock until socket timeout
    (up to 60s). Shutting down and detaching the raw Winsock handle wakes the
    blocked ``recv()`` in milliseconds; the reading thread then closes the
    wrapper safely on exit.

    Returns ``True`` when the raw socket handle was forcibly detached.
    """
    if response is None:
        return False
    sock = extract_response_socket(response)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, TypeError, ValueError, NotImplementedError, AttributeError):
            pass
        try:
            detach = getattr(sock, "detach", None)
            if callable(detach):
                fd = detach()
                if isinstance(fd, int) and fd >= 0:
                    socket.close(fd)
                    return True
        except (OSError, TypeError, ValueError, NotImplementedError, AttributeError):
            pass
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
    return False


def compute_retry_backoff_seconds(
    attempt: int,
    *,
    base: float = 0.35,
    cap: float = 4.0,
    remaining_deadline: float | None = None,
) -> float:
    """Bounded exponential backoff with jitter for 429/5xx gateway retries."""
    step = max(1, int(attempt))
    delay = min(cap, base * (2 ** (step - 1)))
    jitter = delay * random.uniform(0.0, 0.25)
    total = min(cap, delay + jitter)
    if remaining_deadline is not None:
        total = min(total, max(0.0, float(remaining_deadline) * 0.5))
    return max(0.0, total)


def sleep_cancelable(
    seconds: float,
    *,
    is_cancelled,
    deadline: float | None = None,
    poll_interval: float = 0.05,
) -> bool:
    """Sleep up to ``seconds`` while honoring cancellation and deadline.

    Returns ``True`` if sleep completed normally, ``False`` if interrupted.
    """
    end = time.monotonic() + max(0.0, float(seconds))
    if deadline is not None:
        end = min(end, float(deadline))
    while True:
        if callable(is_cancelled) and is_cancelled():
            return False
        remaining = end - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(poll_interval, remaining))
