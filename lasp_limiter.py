"""Process-run scoped request limiting for the LASP MMS SDC host."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable


LASP_HOST = "lasp.colorado.edu"
LASP_MAX_CONCURRENT_REQUESTS = 4
LASP_429_INITIAL_COOLDOWN_SECONDS = 30.0
LASP_429_MAX_COOLDOWN_SECONDS = 300.0
LASP_RECOVERY_SUCCESSES_PER_STEP = 2


def parse_retry_after(value: str | None, now_utc: datetime | None = None) -> float | None:
    """Parse Retry-After delta-seconds or HTTP-date; return None if malformed."""

    if value is None:
        return None
    text = value.strip()
    if text.isdigit():
        return float(text)
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = now_utc or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    try:
        remaining = (parsed.astimezone(timezone.utc) - current.astimezone(timezone.utc)).total_seconds()
    except (OverflowError, OSError, ValueError):
        return None
    return max(0.0, remaining) if math.isfinite(remaining) else None


@dataclass(frozen=True)
class LaspCooldown:
    seconds: float
    retry_after: str | None
    used_retry_after: bool
    next_allowed_utc: datetime
    consecutive_429_count: int


@dataclass(frozen=True)
class LaspLimiterSnapshot:
    next_allowed_time: float
    last_request_start: float | None
    current_min_interval: float
    consecutive_429_count: int
    global_cooldown_until: float
    active_requests: int


class LaspRequestLimiter:
    """Coordinate LASP concurrency and the process-wide request-start rate."""

    def __init__(
        self,
        min_request_interval_seconds: float,
        *,
        max_active_requests: int = LASP_MAX_CONCURRENT_REQUESTS,
        initial_cooldown_seconds: float = LASP_429_INITIAL_COOLDOWN_SECONDS,
        max_cooldown_seconds: float = LASP_429_MAX_COOLDOWN_SECONDS,
        recovery_successes_per_step: int = LASP_RECOVERY_SUCCESSES_PER_STEP,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] | None = None,
        waiter: Callable[[float, threading.Event | None], bool] | None = None,
    ) -> None:
        if min_request_interval_seconds < 0:
            raise ValueError("min_request_interval_seconds must be >= 0")
        if not 1 <= max_active_requests <= LASP_MAX_CONCURRENT_REQUESTS:
            raise ValueError(
                f"max_active_requests must be between 1 and {LASP_MAX_CONCURRENT_REQUESTS}"
            )
        if initial_cooldown_seconds <= 0 or max_cooldown_seconds < initial_cooldown_seconds:
            raise ValueError("invalid LASP cooldown bounds")
        if recovery_successes_per_step < 1:
            raise ValueError("recovery_successes_per_step must be >= 1")
        self.lock = threading.RLock()
        self._condition = threading.Condition(self.lock)
        self._active_requests = 0
        self._monotonic = monotonic
        self._utcnow = utcnow or (lambda: datetime.now(timezone.utc))
        self._waiter = waiter or self._default_waiter
        self.base_min_interval = float(min_request_interval_seconds)
        self.max_active_requests = int(max_active_requests)
        self.initial_cooldown_seconds = float(initial_cooldown_seconds)
        self.max_cooldown_seconds = float(max_cooldown_seconds)
        self.recovery_successes_per_step = recovery_successes_per_step
        self.next_allowed_time = 0.0
        self.last_request_start: float | None = None
        self.current_min_interval = self.base_min_interval
        self.consecutive_429_count = 0
        self.global_cooldown_until = 0.0
        self._successful_requests_since_recovery = 0

    @staticmethod
    def _default_waiter(delay: float, cancel_event: threading.Event | None) -> bool:
        if cancel_event is not None:
            return cancel_event.wait(delay)
        time.sleep(delay)
        return False

    @staticmethod
    def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt

    def acquire(self, cancel_event: threading.Event | None = None) -> float:
        """Wait interruptibly, reserve one start time, and claim a transfer slot."""

        waited = 0.0
        while True:
            self._raise_if_cancelled(cancel_event)
            with self._condition:
                while self._active_requests >= self.max_active_requests:
                    self._raise_if_cancelled(cancel_event)
                    self._condition.wait(timeout=0.1 if cancel_event is not None else None)
                now = self._monotonic()
                interval_allowed = (
                    self.last_request_start + self.current_min_interval
                    if self.last_request_start is not None
                    else now
                )
                allowed = max(self.next_allowed_time, self.global_cooldown_until, interval_allowed)
                delay = max(0.0, allowed - now)
                if delay <= 0:
                    self._active_requests += 1
                    self.last_request_start = now
                    self.next_allowed_time = now + self.current_min_interval
                    return waited
            if self._waiter(delay, cancel_event):
                raise KeyboardInterrupt
            waited += delay

    def release(self) -> None:
        with self._condition:
            if self._active_requests <= 0:
                raise RuntimeError("no LASP request slot is active")
            self._active_requests -= 1
            self._condition.notify_all()

    def record_429(self, retry_after: str | None) -> LaspCooldown:
        """Publish one host-wide cooldown before the active request is released."""

        with self._condition:
            now_mono = self._monotonic()
            now_utc = self._utcnow()
            parsed = parse_retry_after(retry_after, now_utc)
            self.consecutive_429_count += 1
            fallback = min(
                self.max_cooldown_seconds,
                self.initial_cooldown_seconds
                * (2 ** min(self.consecutive_429_count - 1, 30)),
            )
            cooldown = parsed if parsed is not None else fallback
            self.global_cooldown_until = max(self.global_cooldown_until, now_mono + cooldown)
            self.next_allowed_time = max(self.next_allowed_time, self.global_cooldown_until)
            adaptive_interval = min(self.max_cooldown_seconds, cooldown)
            self.current_min_interval = max(self.base_min_interval, self.current_min_interval, adaptive_interval)
            self._successful_requests_since_recovery = 0
            self._condition.notify_all()
            remaining = max(0.0, self.global_cooldown_until - now_mono)
            return LaspCooldown(
                seconds=remaining,
                retry_after=retry_after,
                used_retry_after=parsed is not None,
                next_allowed_utc=now_utc + timedelta(seconds=remaining),
                consecutive_429_count=self.consecutive_429_count,
            )

    def record_success(self) -> None:
        """Recover both request interval and 429 pressure after stable successes."""

        with self.lock:
            if (
                self.current_min_interval <= self.base_min_interval
                and self.consecutive_429_count == 0
            ):
                self.current_min_interval = self.base_min_interval
                self._successful_requests_since_recovery = 0
                return
            self._successful_requests_since_recovery += 1
            if self._successful_requests_since_recovery < self.recovery_successes_per_step:
                return
            self.current_min_interval = max(self.base_min_interval, self.current_min_interval / 2.0)
            self.consecutive_429_count = max(0, self.consecutive_429_count - 1)
            interval_allowed = (
                self.last_request_start + self.current_min_interval
                if self.last_request_start is not None
                else self._monotonic()
            )
            self.next_allowed_time = max(self.global_cooldown_until, interval_allowed)
            self._successful_requests_since_recovery = 0

    def snapshot(self) -> LaspLimiterSnapshot:
        with self.lock:
            return LaspLimiterSnapshot(
                next_allowed_time=self.next_allowed_time,
                last_request_start=self.last_request_start,
                current_min_interval=self.current_min_interval,
                consecutive_429_count=self.consecutive_429_count,
                global_cooldown_until=self.global_cooldown_until,
                active_requests=self._active_requests,
            )
