from __future__ import annotations

import logging
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import downloads
import sources
from core import DEFAULT_TREE_OPTIONS, DownloadTask, ResolveStats, validate_options
from downloads import TransientDownloadError, download_from_url
from lasp_limiter import LASP_MAX_CONCURRENT_REQUESTS, LaspRequestLimiter, parse_retry_after
from tests.support import LocalHTTPServer, OfflineTestCase, send_response


CDF_PAYLOAD = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.utc = datetime(2026, 9, 2, 12, 58, tzinfo=timezone.utc)
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.value

    def utcnow(self) -> datetime:
        return self.utc

    def wait(self, delay: float, cancel_event: threading.Event | None) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return True
        self.waits.append(delay)
        self.value += delay
        return False

    def advance(self, seconds: float) -> None:
        self.value += seconds


def make_limiter(clock: FakeClock, interval: float = 5.0) -> LaspRequestLimiter:
    return LaspRequestLimiter(
        interval,
        monotonic=clock.monotonic,
        utcnow=clock.utcnow,
        waiter=clock.wait,
    )


def make_options(root: Path, *, retries: int = 1, concurrent: int = 2):
    raw = dict(DEFAULT_TREE_OPTIONS)
    raw.update(
        {
            "download_dir": str(root),
            "source_priority": ["official", "cdaweb", "spdf"],
            "max_concurrent": concurrent,
            "max_retries": retries,
            "timeout_seconds": 1,
            "confirm_before_download": False,
            "resume": True,
            "overwrite_lower_version": True,
            "progress": False,
            "cache_remote_listing": True,
            "lasp_min_request_interval_seconds": 0,
        }
    )
    return validate_options(raw)


def make_task(root: Path, url: str, *, source: str = "official", mission: str = "mms") -> DownloadTask:
    local_path = root / mission / "data.cdf"
    return DownloadTask(
        source=source,
        mission=mission,
        spacecraft="mms1" if mission == "mms" else None,
        user_path=f"{mission}/data",
        resolved_remote_dir=url.rsplit("/", 1)[0] + "/",
        remote_url=url,
        local_path=local_path,
        temp_path=local_path.with_name(local_path.name + ".part"),
        file_name=local_path.name,
        year="2026",
        month="09",
        version_text=None,
        version=None,
        size=len(CDF_PAYLOAD),
        logical_key=(mission, "data"),
        action="download",
    )


class LaspLimiterTests(OfflineTestCase):
    def test_lasp_concurrency_hard_limit_cannot_be_configured_above_four(self) -> None:
        with self.assertRaises(ValueError):
            LaspRequestLimiter(0, max_active_requests=5)

    def test_lasp_allows_four_active_requests_and_blocks_the_fifth(self) -> None:
        limiter = LaspRequestLimiter(0)
        four_entered = threading.Event()
        release_active = threading.Event()
        entered: list[int] = []
        active_counts: list[int] = []
        state_lock = threading.Lock()

        def worker(index: int) -> None:
            limiter.acquire()
            with state_lock:
                entered.append(index)
                active_counts.append(limiter.snapshot().active_requests)
                if len(entered) == LASP_MAX_CONCURRENT_REQUESTS:
                    four_entered.set()
            release_active.wait(2)
            limiter.release()

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(5)]
        for thread in threads:
            thread.start()
        self.assertTrue(four_entered.wait(1))
        time.sleep(0.05)
        self.assertEqual(4, len(entered))
        self.assertEqual(4, limiter.snapshot().active_requests)
        release_active.set()
        for thread in threads:
            thread.join(1)
        self.assertEqual(5, len(entered))
        self.assertLessEqual(max(active_counts), LASP_MAX_CONCURRENT_REQUESTS)

    def test_concurrent_workers_share_one_atomic_request_start_schedule(self) -> None:
        interval = 0.03
        limiter = LaspRequestLimiter(interval)
        starts: list[float] = []
        starts_lock = threading.Lock()

        def worker() -> None:
            limiter.acquire()
            with starts_lock:
                starts.append(time.monotonic())
            limiter.release()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(1)

        ordered = sorted(starts)
        self.assertEqual(4, len(ordered))
        self.assertTrue(all(right - left >= 0.02 for left, right in zip(ordered, ordered[1:])))

    def test_request_start_interval_and_long_request_behavior(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=5)
        limiter.acquire()
        limiter.release()
        limiter.acquire()
        self.assertEqual(5.0, clock.value)
        limiter.release()

        clock.advance(20)
        waits_before = list(clock.waits)
        limiter.acquire()
        self.assertEqual(waits_before, clock.waits)
        self.assertEqual(25.0, limiter.snapshot().last_request_start)
        limiter.release()

    def test_one_429_blocks_the_next_worker_globally(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=0)
        limiter.acquire()
        limiter.record_429(None)
        limiter.release()

        limiter.acquire()
        self.assertEqual([30.0], clock.waits)
        self.assertEqual(30.0, limiter.snapshot().last_request_start)
        limiter.release()

    def test_429_keeps_existing_transfers_but_blocks_every_new_start(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=0)
        limiter.acquire()
        limiter.acquire()
        self.assertEqual(2, limiter.snapshot().active_requests)

        limiter.record_429("30")
        limiter.release()
        self.assertEqual(1, limiter.snapshot().active_requests)

        limiter.acquire()
        self.assertEqual([30.0], clock.waits)
        self.assertEqual(2, limiter.snapshot().active_requests)
        limiter.release()
        limiter.release()

    def test_retry_after_delta_seconds(self) -> None:
        self.assertEqual(120.0, parse_retry_after("120"))

    def test_retry_after_overrides_the_shorter_local_fallback(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=0)
        cooldown = limiter.record_429("120")
        self.assertTrue(cooldown.used_retry_after)
        self.assertEqual(120.0, cooldown.seconds)

        limiter.acquire()
        self.assertEqual([120.0], clock.waits)
        limiter.release()

    def test_retry_after_http_date_and_expired_date(self) -> None:
        now = datetime(2026, 9, 2, 12, 58, tzinfo=timezone.utc)
        self.assertEqual(120.0, parse_retry_after("Wed, 02 Sep 2026 13:00:00 GMT", now))
        self.assertEqual(0.0, parse_retry_after("Wed, 02 Sep 2026 12:00:00 GMT", now))

    def test_malformed_retry_after_uses_adaptive_fallback(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=5)
        cooldown = limiter.record_429("not-a-date")
        self.assertFalse(cooldown.used_retry_after)
        self.assertEqual(30.0, cooldown.seconds)

    def test_consecutive_429_backoff_is_capped(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=5)
        observed = [limiter.record_429(None).seconds for _ in range(6)]
        self.assertEqual([30.0, 60.0, 120.0, 240.0, 300.0, 300.0], observed)

    def test_success_recovers_gradually(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=5)
        limiter.record_429(None)
        limiter.record_success()
        self.assertEqual(30.0, limiter.snapshot().current_min_interval)
        limiter.record_success()
        self.assertEqual(15.0, limiter.snapshot().current_min_interval)
        for _ in range(4):
            limiter.record_success()
        self.assertEqual(5.0, limiter.snapshot().current_min_interval)

    def test_one_success_does_not_reset_429_backoff_pressure(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=5)
        self.assertEqual(30.0, limiter.record_429(None).seconds)
        limiter.record_success()
        self.assertEqual(1, limiter.snapshot().consecutive_429_count)
        self.assertEqual(60.0, limiter.record_429(None).seconds)

    def test_cancel_event_interrupts_a_long_cooldown(self) -> None:
        limiter = LaspRequestLimiter(0)
        limiter.record_429("300")
        cancel_event = threading.Event()
        started = threading.Event()
        interrupted: list[bool] = []

        def worker() -> None:
            started.set()
            try:
                limiter.acquire(cancel_event)
            except KeyboardInterrupt:
                interrupted.append(True)

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(started.wait(1))
        cancel_event.set()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual([True], interrupted)

    def test_download_429_blocks_discovery_on_the_same_limiter(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=0)

        def curl_429(args, _cancel_event):
            header_path = Path(args[args.index("--dump-header") + 1])
            header_path.write_text(
                "HTTP/1.1 429 Too Many Requests\r\nContent-Length: 0\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 22, "CURL_HTTP_CODE:429", "HTTP 429", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = make_options(root)
            task = make_task(root, "https://lasp.colorado.edu/mms/sdc/public/data/data.cdf")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=curl_429
            ), self.assertRaises(TransientDownloadError):
                download_from_url(
                    task,
                    task.remote_url,
                    task.size,
                    task.source,
                    options,
                    mock.Mock(),
                    mock.Mock(spec=logging.Logger),
                    lasp_limiter=limiter,
                )

            discovery_starts: list[float] = []
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.headers = {"Content-Type": "text/plain"}
            response.read.return_value = b"file.cdf"

            def urlopen(*_args, **_kwargs):
                discovery_starts.append(clock.value)
                return response

            adapter = sources.MmsOfficialSourceAdapter(
                options,
                ResolveStats(),
                mock.Mock(spec=logging.Logger),
                limiter,
            )
            with mock.patch.object(sources.urllib.request, "urlopen", side_effect=urlopen):
                self.assertEqual("file.cdf", adapter._fetch_api_text(adapter.file_info_api))

        self.assertEqual([30.0], discovery_starts)

    def test_non_lasp_download_ignores_lasp_cooldown(self) -> None:
        clock = FakeClock()
        limiter = make_limiter(clock, interval=0)
        limiter.record_429("300")

        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = make_options(root)
            task = make_task(root, server.url, source="spdf")
            written = download_from_url(
                task,
                task.remote_url,
                task.size,
                task.source,
                options,
                mock.Mock(),
                mock.Mock(spec=logging.Logger),
                lasp_limiter=limiter,
            )

        self.assertEqual(len(CDF_PAYLOAD), written)
        self.assertEqual(0.0, clock.value)
