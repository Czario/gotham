"""Shared Groq sliding-window RPM/TPM rate limiter (Stage 4 C5)."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque

logger = logging.getLogger(__name__)


class GroqRateLimiter:
    """Thread-safe sliding-window rate limiter for Groq API (RPM + TPM budgets).

    Parameters
    ----------
    rpm:
        Maximum requests per 60-second sliding window.
    tpm:
        Maximum tokens (input + output) per 60-second sliding window.
    admit_oversize:
        When ``True`` (filings behavior), clamps a single request's reservation
        to ``tpm`` and admits after at most 3 wait cycles so an oversize prompt
        cannot deadlock the worker.  When ``False`` (legacy earnings behavior,
        KB-9 — fixed in Stage 5 EA-3), loops until ``estimated_tokens <= tpm``.
    """

    _WINDOW: float = 60.0

    def __init__(
        self,
        rpm: int,
        tpm: int,
        *,
        admit_oversize: bool = True,
    ) -> None:
        self._rpm = rpm
        self._tpm = tpm
        self._admit_oversize = admit_oversize
        self._lock = threading.Lock()
        self._req_times: deque[float] = deque()
        self._tok_log: list[list[float | int]] = []

    def _expire(self, now: float) -> None:
        cutoff = now - self._WINDOW
        while self._req_times and self._req_times[0] < cutoff:
            self._req_times.popleft()
        self._tok_log = [e for e in self._tok_log if e[0] >= cutoff]

    def acquire(self, estimated_tokens: int) -> list[float | int]:
        """Block until the RPM and TPM budgets allow a new request."""
        effective_tokens = (
            min(estimated_tokens, self._tpm)
            if (self._admit_oversize and self._tpm > 0)
            else estimated_tokens
        )
        entry: list[float | int] = [0.0, effective_tokens]
        attempts = 0
        while True:
            with self._lock:
                now = time.monotonic()
                self._expire(now)
                current_rpm = len(self._req_times)
                current_tpm = sum(int(e[1]) for e in self._tok_log)
                rpm_ok = current_rpm < self._rpm
                tpm_ok = current_tpm + effective_tokens <= self._tpm
                if rpm_ok and tpm_ok:
                    entry[0] = now
                    self._req_times.append(now)
                    self._tok_log.append(entry)
                    return entry
                wait = 0.1
                if not rpm_ok and self._req_times:
                    wait = max(wait, self._WINDOW - (now - self._req_times[0]) + 0.1)
                if not tpm_ok:
                    need = current_tpm + effective_tokens - self._tpm
                    drained = 0
                    for e in self._tok_log:
                        drained += int(e[1])
                        if drained >= need:
                            wait = max(wait, self._WINDOW - (now - float(e[0])) + 0.1)
                            break
                logger.info(
                    "Groq rate limit: waiting %.1fs "
                    "(window=%d req/%d tok, budget=%d rpm/%d tpm)",
                    wait,
                    current_rpm,
                    current_tpm,
                    self._rpm,
                    self._tpm,
                )
            time.sleep(wait)
            attempts += 1
            if self._admit_oversize and attempts >= 3:
                with self._lock:
                    now = time.monotonic()
                    self._expire(now)
                    entry[0] = now
                    self._req_times.append(now)
                    self._tok_log.append(entry)
                    return entry

    def update_actual(self, entry: list[float | int], actual_tokens: int) -> None:
        """Replace the estimated token count in *entry* with the real API count."""
        with self._lock:
            entry[1] = actual_tokens


__all__ = ["GroqRateLimiter"]
