"""Thread-safe, local-only progress reporting for individual LASP downloads."""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from core import DownloadTask, human_bytes
from lasp_limiter import LASP_MAX_CONCURRENT_REQUESTS, LaspRequestLimiter


LASP_PROGRESS_REFRESH_INTERVAL_SECONDS = 1.0
LASP_PROGRESS_EMA_ALPHA = 0.35


@dataclass(frozen=True)
class LaspFileProgress:
    key: str
    file_name: str
    state: str
    downloaded_bytes: int
    total_bytes: int | None
    percent: float | None
    speed_bytes_per_second: float
    eta_seconds: float | None
    attempt: int
    max_attempts: int
    wait_seconds: float
    error: str
    average_bytes_per_second: float
    duration_seconds: float


@dataclass
class _ProgressEntry:
    key: str
    file_name: str
    part_path: Path
    total_bytes: int | None
    state: str = "queued"
    downloaded_bytes: int = 0
    last_size: int = 0
    last_sample_time: float = 0.0
    speed_bytes_per_second: float = 0.0
    attempt: int = 0
    max_attempts: int = 0
    wait_until: float = 0.0
    error: str = ""
    transfer_started_at: float | None = None
    active_duration_seconds: float = 0.0
    transferred_bytes: int = 0


@dataclass(frozen=True)
class _ProgressEvent:
    kind: str
    key: str
    detail: str = ""


def _existing_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


class LaspProgressTracker:
    """Workers update lifecycle state; one renderer samples the local part files."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        ema_alpha: float = LASP_PROGRESS_EMA_ALPHA,
    ) -> None:
        if not 0 < ema_alpha <= 1:
            raise ValueError("ema_alpha must be in (0, 1]")
        self._monotonic = monotonic
        self._ema_alpha = float(ema_alpha)
        self._lock = threading.Lock()
        self._entries: dict[str, _ProgressEntry] = {}
        self._events: list[_ProgressEvent] = []

    @staticmethod
    def task_key(task: DownloadTask) -> str:
        return str(task.local_path)

    def now(self) -> float:
        return self._monotonic()

    def register(self, task: DownloadTask) -> None:
        key = self.task_key(task)
        current = _existing_size(task.temp_path)
        with self._lock:
            self._entries.setdefault(
                key,
                _ProgressEntry(
                    key=key,
                    file_name=task.file_name,
                    part_path=task.temp_path,
                    total_bytes=task.size,
                    downloaded_bytes=current,
                    last_size=current,
                    last_sample_time=self._monotonic(),
                ),
            )

    def waiting_for_limiter(self, task: DownloadTask, attempt: int, max_attempts: int) -> None:
        key = self.task_key(task)
        with self._lock:
            entry = self._entries[key]
            entry.state = "waiting"
            entry.attempt = attempt
            entry.max_attempts = max_attempts
            entry.wait_until = 0.0

    def start_transfer(self, task: DownloadTask, attempt: int, max_attempts: int) -> None:
        key = self.task_key(task)
        current = _existing_size(task.temp_path)
        now = self._monotonic()
        with self._lock:
            entry = self._entries[key]
            entry.state = "active"
            entry.downloaded_bytes = current
            entry.last_size = current
            entry.last_sample_time = now
            entry.speed_bytes_per_second = 0.0
            entry.attempt = attempt
            entry.max_attempts = max_attempts
            entry.wait_until = 0.0
            entry.transfer_started_at = now
            self._events.append(_ProgressEvent("started", key))

    def sample(self) -> None:
        now = self._monotonic()
        with self._lock:
            active = [
                (entry.key, entry.part_path, entry.last_size, entry.last_sample_time)
                for entry in self._entries.values()
                if entry.state == "active"
            ]
        sizes = {key: _existing_size(path) for key, path, _size, _when in active}
        with self._lock:
            for key, _path, previous_size, previous_time in active:
                entry = self._entries.get(key)
                if entry is None or entry.state != "active":
                    continue
                if entry.last_size != previous_size or entry.last_sample_time != previous_time:
                    continue
                current = sizes[key]
                elapsed = now - previous_time
                if current < previous_size:
                    entry.speed_bytes_per_second = 0.0
                elif elapsed > 0:
                    delta = current - previous_size
                    latest = delta / elapsed
                    if entry.speed_bytes_per_second <= 0:
                        entry.speed_bytes_per_second = latest
                    else:
                        alpha = self._ema_alpha
                        entry.speed_bytes_per_second = (
                            alpha * latest + (1.0 - alpha) * entry.speed_bytes_per_second
                        )
                    entry.transferred_bytes += delta
                entry.downloaded_bytes = current
                entry.last_size = current
                entry.last_sample_time = now

    def transfer_stopped(self, task: DownloadTask) -> None:
        self.sample()
        key = self.task_key(task)
        now = self._monotonic()
        with self._lock:
            entry = self._entries[key]
            if entry.transfer_started_at is not None:
                entry.active_duration_seconds += max(0.0, now - entry.transfer_started_at)
            entry.transfer_started_at = None
            entry.speed_bytes_per_second = 0.0
            if entry.state == "active":
                entry.state = "validating"

    def retry(self, task: DownloadTask, next_attempt: int, max_attempts: int, delay: float, error: object) -> None:
        key = self.task_key(task)
        now = self._monotonic()
        current = _existing_size(task.temp_path)
        with self._lock:
            entry = self._entries[key]
            entry.state = "retry"
            entry.downloaded_bytes = current
            entry.last_size = current
            entry.last_sample_time = now
            entry.speed_bytes_per_second = 0.0
            entry.attempt = next_attempt
            entry.max_attempts = max_attempts
            entry.wait_until = now + max(0.0, delay)
            entry.error = str(error)
            self._events.append(_ProgressEvent("retry", key))

    def cooldown(self, task: DownloadTask, seconds: float) -> None:
        with self._lock:
            self._events.append(
                _ProgressEvent("cooldown", self.task_key(task), f"{max(0.0, seconds):.0f}")
            )

    def completed(self, task: DownloadTask) -> None:
        self.transfer_stopped(task)
        key = self.task_key(task)
        current = _existing_size(task.local_path)
        with self._lock:
            entry = self._entries[key]
            entry.state = "completed"
            entry.downloaded_bytes = entry.total_bytes if entry.total_bytes is not None else current
            entry.speed_bytes_per_second = 0.0
            self._events.append(_ProgressEvent("completed", key))

    def failed(self, task: DownloadTask, error: object) -> None:
        self.transfer_stopped(task)
        key = self.task_key(task)
        current = _existing_size(task.temp_path)
        with self._lock:
            entry = self._entries[key]
            entry.state = "failed"
            entry.downloaded_bytes = current
            entry.error = str(error)
            entry.speed_bytes_per_second = 0.0
            self._events.append(_ProgressEvent("failed", key))

    def snapshots(self) -> tuple[LaspFileProgress, ...]:
        now = self._monotonic()
        with self._lock:
            result = []
            for entry in self._entries.values():
                total = entry.total_bytes
                percent = None if total is None or total <= 0 else min(100.0, 100.0 * entry.downloaded_bytes / total)
                remaining = None if total is None else max(0, total - entry.downloaded_bytes)
                eta = (
                    remaining / entry.speed_bytes_per_second
                    if remaining is not None and entry.speed_bytes_per_second > 0
                    else None
                )
                wait_seconds = max(0.0, entry.wait_until - now)
                duration = entry.active_duration_seconds
                if entry.transfer_started_at is not None:
                    duration += max(0.0, now - entry.transfer_started_at)
                average = entry.transferred_bytes / duration if duration > 0 else 0.0
                result.append(
                    LaspFileProgress(
                        key=entry.key,
                        file_name=entry.file_name,
                        state=entry.state,
                        downloaded_bytes=entry.downloaded_bytes,
                        total_bytes=total,
                        percent=percent,
                        speed_bytes_per_second=entry.speed_bytes_per_second,
                        eta_seconds=eta,
                        attempt=entry.attempt,
                        max_attempts=entry.max_attempts,
                        wait_seconds=wait_seconds,
                        error=entry.error,
                        average_bytes_per_second=average,
                        duration_seconds=duration,
                    )
                )
            return tuple(result)

    def pop_events(self) -> tuple[_ProgressEvent, ...]:
        with self._lock:
            events = tuple(self._events)
            self._events.clear()
            return events


def _duration_text(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    value = int(round(seconds))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


class LaspProgressRenderer:
    """Single best-effort renderer; failures never propagate into transfer workers."""

    def __init__(
        self,
        tracker: LaspProgressTracker,
        limiter: LaspRequestLimiter,
        logger,
        *,
        stream: TextIO | None = None,
        refresh_interval: float = LASP_PROGRESS_REFRESH_INTERVAL_SECONDS,
        is_tty: bool | None = None,
    ) -> None:
        self.tracker = tracker
        self.limiter = limiter
        self.logger = logger
        self.stream = stream if stream is not None else sys.stdout
        detected_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.is_tty = detected_tty if is_tty is None else is_tty
        self.refresh_interval = refresh_interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._rendered_lines = 0

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="lasp-progress", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.refresh_interval + 0.5))
        self.render_once(final=True)

    def _run(self) -> None:
        try:
            while not self._stop_event.wait(self.refresh_interval):
                self.render_once()
        except Exception:
            self.logger.exception("LASP progress renderer disabled after unexpected failure")

    def _clear_dynamic(self) -> None:
        if self.is_tty and self._rendered_lines:
            self.stream.write(f"\x1b[{self._rendered_lines}A\r\x1b[J")
            self._rendered_lines = 0

    def _event_text(self, event: _ProgressEvent, by_key: dict[str, LaspFileProgress]) -> str | None:
        item = by_key.get(event.key)
        if item is None:
            return None
        if event.kind == "started":
            active = sum(progress.state == "active" for progress in by_key.values())
            return (
                f"LASP worker start: {item.file_name} "
                f"(attempt {item.attempt}/{item.max_attempts}, active={active}/{LASP_MAX_CONCURRENT_REQUESTS})"
            )
        if event.kind == "retry":
            return (
                f"LASP retry {item.attempt}/{item.max_attempts}: {item.file_name}; "
                f"partial {human_bytes(item.downloaded_bytes)}, waiting {item.wait_seconds:.0f}s; {item.error}"
            )
        if event.kind == "cooldown":
            return f"LASP HTTP 429: global cooldown activated for {event.detail}s ({item.file_name})"
        if event.kind == "completed":
            return (
                f"✓ {item.file_name} — {human_bytes(item.downloaded_bytes)} downloaded, "
                f"avg {human_bytes(item.average_bytes_per_second)}/s, {item.duration_seconds:.1f}s"
            )
        if event.kind == "failed":
            return f"✗ {item.file_name} — failed after {item.attempt}/{item.max_attempts}: {item.error}"
        return None

    def _dashboard(self, snapshots: tuple[LaspFileProgress, ...]) -> str:
        visible = [
            item
            for item in snapshots
            if item.state in {"waiting", "active", "validating", "retry"}
        ]
        active = [item for item in visible if item.state == "active"]
        total_speed = sum(item.speed_bytes_per_second for item in active)
        lines = [
            f"LASP downloads [{len(active)}/{LASP_MAX_CONCURRENT_REQUESTS} active]  "
            f"Total current throughput: {human_bytes(total_speed)}/s"
        ]
        limiter_state = self.limiter.snapshot()
        cooldown_remaining = max(0.0, limiter_state.global_cooldown_until - self.tracker.now())
        if cooldown_remaining > 0:
            lines.append(f"Global cooldown: {cooldown_remaining:.0f}s remaining (Reason: HTTP 429)")
        for item in visible:
            lines.append(item.file_name)
            if item.state == "active":
                percent = f"{item.percent:.1f}%" if item.percent is not None else "unknown %"
                total = human_bytes(item.total_bytes) if item.total_bytes is not None else "unknown"
                lines.append(
                    f"  {human_bytes(item.downloaded_bytes)} / {total}  {percent}  "
                    f"{human_bytes(item.speed_bytes_per_second)}/s  ETA {_duration_text(item.eta_seconds)}"
                )
            elif item.state == "retry":
                lines.append(
                    f"  retry {item.attempt}/{item.max_attempts}  partial {human_bytes(item.downloaded_bytes)}  "
                    f"waiting {item.wait_seconds:.0f}s"
                )
            elif item.state == "waiting" and cooldown_remaining > 0:
                lines.append(
                    f"  attempt {item.attempt}/{item.max_attempts}  partial {human_bytes(item.downloaded_bytes)}  "
                    "waiting for LASP cooldown"
                )
            else:
                lines.append(f"  {item.state}  partial {human_bytes(item.downloaded_bytes)}")
        if cooldown_remaining > 0:
            waiting = sum(
                item.state in {"queued", "waiting", "retry"}
                for item in snapshots
            )
            if waiting:
                lines.append(f"{waiting} queued/retrying task(s) waiting for LASP cooldown")
        return "\n".join(lines) + "\n" if visible else ""

    def render_once(self, *, final: bool = False) -> None:
        try:
            self.tracker.sample()
            snapshots = self.tracker.snapshots()
            by_key = {item.key: item for item in snapshots}
            events = self.tracker.pop_events()
            if self.is_tty:
                self._clear_dynamic()
                for event in events:
                    if event.kind not in {"started", "retry"}:
                        text = self._event_text(event, by_key)
                        if text:
                            self.stream.write(text + "\n")
                dashboard = "" if final else self._dashboard(snapshots)
                if dashboard:
                    self.stream.write(dashboard)
                    self._rendered_lines = len(dashboard.splitlines())
            else:
                for event in events:
                    text = self._event_text(event, by_key)
                    if text:
                        self.stream.write(text + "\n")
            self.stream.flush()
        except Exception:
            self.logger.exception("LASP progress render failed")
