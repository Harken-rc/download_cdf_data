"""Thread-safe, local-only progress reporting for individual LASP downloads."""

from __future__ import annotations

import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from core import DownloadTask, human_bytes
from lasp_limiter import LASP_MAX_CONCURRENT_REQUESTS, LaspRequestLimiter


LASP_PROGRESS_REFRESH_INTERVAL_SECONDS = 1.5
LASP_PROGRESS_SAMPLE_INTERVAL_SECONDS = 0.5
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
    slot: int | None


@dataclass(frozen=True)
class LaspProgressCounts:
    planned: int
    processed: int
    downloaded: int
    skipped: int
    failed: int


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
    slot: int | None = None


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


def _sample_size(path: Path) -> int | None:
    try:
        return path.stat().st_size if path.is_file() else None
    except OSError:
        return None


class LaspProgressTracker:
    """Workers update lifecycle state; one renderer samples the local part files."""

    def __init__(
        self,
        *,
        planned_total: int | None = None,
        downloaded: int = 0,
        skipped: int = 0,
        failed: int = 0,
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
        self._planned_total = planned_total
        self._initial_processed = downloaded + skipped + failed
        self._downloaded = downloaded
        self._skipped = skipped
        self._failed = failed

    def _claim_slot(self, entry: _ProgressEntry) -> None:
        if entry.slot is not None:
            return
        used = {item.slot for item in self._entries.values() if item.slot is not None}
        for slot in range(1, LASP_MAX_CONCURRENT_REQUESTS + 1):
            if slot not in used:
                entry.slot = slot
                return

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
            self._claim_slot(entry)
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
            self._claim_slot(entry)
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
        sizes = {key: _sample_size(path) for key, path, _size, _when in active}
        with self._lock:
            for key, _path, previous_size, previous_time in active:
                entry = self._entries.get(key)
                if entry is None or entry.state != "active":
                    continue
                if entry.last_size != previous_size or entry.last_sample_time != previous_time:
                    continue
                current = sizes[key]
                if current is None:
                    continue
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
        key = self.task_key(task)
        current = _existing_size(task.local_path)
        now = self._monotonic()
        with self._lock:
            entry = self._entries[key]
            if entry.transfer_started_at is not None:
                entry.active_duration_seconds += max(0.0, now - entry.transfer_started_at)
            entry.transfer_started_at = None
            if current >= entry.last_size:
                entry.transferred_bytes += current - entry.last_size
            entry.state = "completed"
            entry.downloaded_bytes = entry.total_bytes if entry.total_bytes is not None else current
            entry.last_size = current
            entry.speed_bytes_per_second = 0.0
            self._events.append(_ProgressEvent("completed", key))
            entry.slot = None
            self._downloaded += 1

    def skipped(self, task: DownloadTask, size: int, event_text: str | None = None) -> None:
        key = self.task_key(task)
        with self._lock:
            entry = self._entries[key]
            entry.state = "skipped"
            entry.downloaded_bytes = size
            entry.speed_bytes_per_second = 0.0
            entry.slot = None
            self._events.append(
                _ProgressEvent("message", key, event_text)
                if event_text is not None
                else _ProgressEvent("skipped", key)
            )
            self._skipped += 1

    def completed_external(
        self,
        task: DownloadTask,
        size: int,
        duration_seconds: float,
        event_text: str,
    ) -> None:
        key = self.task_key(task)
        with self._lock:
            entry = self._entries[key]
            entry.state = "completed"
            entry.downloaded_bytes = size
            entry.transferred_bytes = size
            entry.active_duration_seconds = max(0.0, duration_seconds)
            entry.speed_bytes_per_second = 0.0
            entry.slot = None
            self._events.append(_ProgressEvent("message", key, event_text))
            self._downloaded += 1

    def failed_external(self, task: DownloadTask, error: object, event_text: str) -> None:
        key = self.task_key(task)
        with self._lock:
            entry = self._entries[key]
            entry.state = "failed"
            entry.error = str(error)
            entry.speed_bytes_per_second = 0.0
            entry.slot = None
            self._events.append(_ProgressEvent("message", key, event_text))
            self._failed += 1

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
            entry.slot = None
            self._failed += 1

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
                        slot=entry.slot,
                    )
                )
            return tuple(result)

    def counts(self) -> LaspProgressCounts:
        with self._lock:
            planned = self._planned_total
            if planned is None:
                planned = self._initial_processed + len(self._entries)
            processed = self._downloaded + self._skipped + self._failed
            return LaspProgressCounts(
                planned=planned,
                processed=processed,
                downloaded=self._downloaded,
                skipped=self._skipped,
                failed=self._failed,
            )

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


def _display_width(text: str) -> int:
    width = 0
    for character in text:
        if unicodedata.combining(character):
            continue
        width += 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
    return width


def _truncate_middle(text: str, maximum_width: int) -> str:
    if maximum_width <= 0:
        return ""
    if _display_width(text) <= maximum_width:
        return text
    marker = "..."
    if maximum_width <= len(marker):
        return marker[:maximum_width]
    available = maximum_width - len(marker)
    left_target = (available + 1) // 2
    right_target = available - left_target
    left = ""
    for character in text:
        if _display_width(left + character) > left_target:
            break
        left += character
    right = ""
    for character in reversed(text):
        if _display_width(character + right) > right_target:
            break
        right = character + right
    return left + marker + right


def _truncate_end(text: str, maximum_width: int) -> str:
    if maximum_width <= 0:
        return ""
    result = ""
    for character in text:
        if _display_width(result + character) > maximum_width:
            break
        result += character
    return result


def _transfer_size_text(downloaded: int, total: int | None) -> str:
    if total is None or total <= 0:
        return f"{human_bytes(downloaded)}/未知"
    scale = 1.0
    unit = "B"
    for candidate in ("B", "KB", "MB", "GB", "TB", "PB"):
        unit = candidate
        if abs(total / scale) < 1024.0 or candidate == "PB":
            break
        scale *= 1024.0
    return f"{downloaded / scale:.1f}/{total / scale:.1f} {unit}"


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
        sample_interval: float = LASP_PROGRESS_SAMPLE_INTERVAL_SECONDS,
        is_tty: bool | None = None,
        terminal_width: Callable[[], int] | None = None,
    ) -> None:
        self.tracker = tracker
        self.limiter = limiter
        self.logger = logger
        self.stream = stream if stream is not None else sys.stdout
        detected_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.is_tty = detected_tty if is_tty is None else is_tty
        self.refresh_interval = refresh_interval
        self.sample_interval = sample_interval
        self._terminal_width = terminal_width or (
            lambda: shutil.get_terminal_size(fallback=(120, 24)).columns
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._rendered_lines = 0
        self._last_frame: tuple[str, ...] | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self.render_once()
        self._thread = threading.Thread(target=self._run, name="lasp-progress", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.refresh_interval + 0.5))
        self.render_once(final=True)

    def _run(self) -> None:
        try:
            next_render = time.monotonic() + self.refresh_interval
            while not self._stop_event.wait(self.sample_interval):
                self.tracker.sample()
                now = time.monotonic()
                if now >= next_render:
                    self.render_once(sample=False)
                    next_render = now + self.refresh_interval
        except Exception:
            self.logger.exception("LASP progress renderer disabled after unexpected failure")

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
                f"✓ {item.file_name} — {human_bytes(item.downloaded_bytes)}, "
                f"avg {human_bytes(item.average_bytes_per_second)}/s"
            )
        if event.kind == "skipped":
            return f"↷ 已存在  {item.file_name} — {human_bytes(item.downloaded_bytes)}"
        if event.kind == "failed":
            return f"✗ {item.file_name} — failed after {item.attempt}/{item.max_attempts}: {item.error}"
        if event.kind == "message":
            return event.detail
        return None

    def _header(self, counts: LaspProgressCounts, visible_count: int, total_speed: float, width: int) -> str:
        completed = f"LASP  完成 {counts.processed}/{counts.planned}"
        active = f"活跃 {visible_count}/{LASP_MAX_CONCURRENT_REQUESTS}"
        throughput = f"总速 {human_bytes(total_speed)}/s"
        failed = f"失败 {counts.failed}" if counts.failed else None
        optional = [f"新下载 {counts.downloaded}", f"已存在 {counts.skipped}"]
        queue = max(0, counts.planned - counts.processed - visible_count)
        optional.append(f"队列 {queue}")

        def compose(included: list[str]) -> str:
            queue_included = optional[-1] in included
            counters = included[:-1] if queue_included else included
            fields = [completed, *counters, active, throughput]
            if failed is not None:
                fields.append(failed)
            if queue_included:
                fields.append(optional[-1])
            return "  |  ".join(fields)

        included: list[str] = []
        for field in optional:
            candidate = compose([*included, field])
            if _display_width(candidate) < width:
                included.append(field)
            else:
                break
        line = compose(included)
        return _truncate_end(line, max(1, width - 1))

    def _active_row(self, item: LaspFileProgress, cooldown_remaining: float, width: int) -> str:
        prefix = f"[{item.slot}] "
        if item.state == "active":
            percent = f"{item.percent:.1f}%" if item.percent is not None else "未知%"
            status = (
                f"  {_transfer_size_text(item.downloaded_bytes, item.total_bytes)}"
                f"  {percent}  {human_bytes(item.speed_bytes_per_second)}/s"
                f"  ETA {_duration_text(item.eta_seconds)}"
            )
        elif item.state == "retry":
            status = (
                f"  {_transfer_size_text(item.downloaded_bytes, item.total_bytes)}"
                f"  重试 {item.attempt}/{item.max_attempts}  等待 {item.wait_seconds:.0f}s"
            )
        elif item.state == "waiting" and cooldown_remaining > 0:
            status = (
                f"  {_transfer_size_text(item.downloaded_bytes, item.total_bytes)}"
                f"  等待 429 cooldown {cooldown_remaining:.0f}s"
            )
        else:
            status = f"  {_transfer_size_text(item.downloaded_bytes, item.total_bytes)}  {item.state}"
        name_width = max(5, width - 1 - _display_width(prefix) - _display_width(status))
        line = prefix + _truncate_middle(item.file_name, name_width) + status
        return _truncate_end(line, max(1, width - 1))

    def _dashboard_lines(self, snapshots: tuple[LaspFileProgress, ...]) -> tuple[str, ...]:
        width = max(2, self._terminal_width())
        visible = sorted(
            (
                item
                for item in snapshots
                if item.slot is not None
                and item.state in {"waiting", "active", "validating", "retry"}
            ),
            key=lambda item: item.slot or 0,
        )
        active = [item for item in visible if item.state == "active"]
        total_speed = sum(item.speed_bytes_per_second for item in active)
        limiter_state = self.limiter.snapshot()
        cooldown_remaining = max(0.0, limiter_state.global_cooldown_until - self.tracker.now())
        counts = self.tracker.counts()
        by_slot = {item.slot: item for item in visible}
        lines = [self._header(counts, len(visible), total_speed, width)]
        for slot in range(1, LASP_MAX_CONCURRENT_REQUESTS + 1):
            item = by_slot.get(slot)
            lines.append("" if item is None else self._active_row(item, cooldown_remaining, width))
        return tuple(lines)

    def _write_tty_line(self, text: str) -> None:
        width = max(2, self._terminal_width())
        self.stream.write("\r" + _truncate_middle(text, max(1, width - 1)) + "\x1b[K\n")

    def render_once(self, *, final: bool = False, sample: bool = True) -> None:
        try:
            if sample:
                self.tracker.sample()
            snapshots = self.tracker.snapshots()
            by_key = {item.key: item for item in snapshots}
            events = self.tracker.pop_events()
            if self.is_tty:
                event_lines = [
                    text
                    for event in events
                    if event.kind != "started"
                    if (text := self._event_text(event, by_key)) is not None
                ]
                frame = None if final else self._dashboard_lines(snapshots)
                if not event_lines and frame == self._last_frame:
                    return
                if self._rendered_lines:
                    self.stream.write(f"\x1b[{self._rendered_lines}A")
                for text in event_lines:
                    self._write_tty_line(text)
                if final:
                    for _ in range(self._rendered_lines):
                        self.stream.write("\r\x1b[K\n")
                    if self._rendered_lines:
                        self.stream.write(f"\x1b[{self._rendered_lines}A\r")
                    self._rendered_lines = 0
                    self._last_frame = None
                else:
                    assert frame is not None
                    for line in frame:
                        self._write_tty_line(line)
                    self._rendered_lines = len(frame)
                    self._last_frame = frame
            else:
                for event in events:
                    text = self._event_text(event, by_key)
                    if text:
                        self.stream.write(text + "\n")
            self.stream.flush()
        except Exception:
            self.logger.exception("LASP progress render failed")
