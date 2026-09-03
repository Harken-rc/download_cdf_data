from __future__ import annotations

import contextlib
import io
import logging
import tempfile
from pathlib import Path
from unittest import mock

import downloads
from core import DEFAULT_TREE_OPTIONS, DownloadTask, validate_options
from lasp_limiter import LaspRequestLimiter
from lasp_progress import LaspProgressRenderer, LaspProgressTracker
from tests.support import OfflineTestCase


MIB = 1024 * 1024
CDF_PAYLOAD = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def monotonic(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def make_task(root: Path, name: str, total: int = 20 * MIB) -> DownloadTask:
    local_path = root / "mms" / name
    return DownloadTask(
        source="official",
        mission="mms",
        spacecraft="mms1",
        user_path="mms/mms1/fgm/brst/l2",
        resolved_remote_dir="https://lasp.colorado.edu/mms/sdc/public/data/",
        remote_url=f"https://lasp.colorado.edu/mms/sdc/public/data/{name}",
        local_path=local_path,
        temp_path=local_path.with_name(local_path.name + ".part"),
        file_name=name,
        year="2026",
        month="09",
        version_text=None,
        version=None,
        size=total,
        logical_key=("mms", name),
        action="download",
    )


class LaspProgressTests(OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock()

    def tracker(self) -> LaspProgressTracker:
        return LaspProgressTracker(monotonic=self.clock.monotonic, ema_alpha=0.5)

    def test_single_file_speed_uses_local_part_growth(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "one.cdf")
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.write_bytes(b"x" * (10 * MIB))
            tracker = self.tracker()
            tracker.register(task)
            tracker.start_transfer(task, 1, 5)

            self.clock.advance(1)
            task.temp_path.write_bytes(b"x" * (12 * MIB))
            tracker.sample()

            item = tracker.snapshots()[0]
            self.assertAlmostEqual(2 * MIB, item.speed_bytes_per_second)
            self.assertEqual(12 * MIB, item.downloaded_bytes)

    def test_four_files_keep_independent_speeds(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tasks = [make_task(root, f"file-{index}.cdf") for index in range(1, 5)]
            tracker = self.tracker()
            for task in tasks:
                task.temp_path.parent.mkdir(parents=True, exist_ok=True)
                task.temp_path.touch()
                tracker.register(task)
                tracker.start_transfer(task, 1, 5)

            self.clock.advance(1)
            for index, task in enumerate(tasks, 1):
                task.temp_path.write_bytes(b"x" * (index * MIB))
            tracker.sample()

            speeds = [item.speed_bytes_per_second for item in tracker.snapshots()]
            self.assertEqual([1 * MIB, 2 * MIB, 3 * MIB, 4 * MIB], speeds)

    def test_resume_baseline_excludes_preexisting_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "resume.cdf", total=510 * MIB)
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.write_bytes(b"x" * (5 * MIB))
            tracker = self.tracker()
            tracker.register(task)
            tracker.start_transfer(task, 1, 5)

            self.clock.advance(1)
            task.temp_path.write_bytes(b"x" * (7 * MIB))
            tracker.sample()

            item = tracker.snapshots()[0]
            self.assertAlmostEqual(2 * MIB, item.speed_bytes_per_second)
            self.assertEqual(7 * MIB, item.downloaded_bytes)

    def test_completed_file_is_100_percent_and_no_longer_sampled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "done.cdf", total=2 * MIB)
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.touch()
            tracker = self.tracker()
            tracker.register(task)
            tracker.start_transfer(task, 1, 5)
            self.clock.advance(1)
            task.temp_path.write_bytes(b"x" * (2 * MIB))
            task.temp_path.replace(task.local_path)
            tracker.completed(task)

            item = tracker.snapshots()[0]
            self.assertEqual("completed", item.state)
            self.assertEqual(100.0, item.percent)
            self.assertEqual(0.0, item.speed_bytes_per_second)

    def test_retry_resets_speed_baseline_without_resetting_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "retry.cdf")
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.write_bytes(b"x" * (5 * MIB))
            tracker = self.tracker()
            tracker.register(task)
            tracker.start_transfer(task, 1, 5)
            self.clock.advance(1)
            task.temp_path.write_bytes(b"x" * (7 * MIB))
            tracker.transfer_stopped(task)
            tracker.retry(task, 2, 5, 3, "timeout")
            self.assertEqual(7 * MIB, tracker.snapshots()[0].downloaded_bytes)

            self.clock.advance(3)
            tracker.start_transfer(task, 2, 5)
            self.clock.advance(1)
            task.temp_path.write_bytes(b"x" * (8 * MIB))
            tracker.sample()

            item = tracker.snapshots()[0]
            self.assertEqual(8 * MIB, item.downloaded_bytes)
            self.assertAlmostEqual(1 * MIB, item.speed_bytes_per_second)

    def test_tty_dashboard_shows_four_per_file_speeds_and_total(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tracker = self.tracker()
            tasks = [make_task(root, f"mms{index}.cdf") for index in range(1, 5)]
            for task in tasks:
                task.temp_path.parent.mkdir(parents=True, exist_ok=True)
                task.temp_path.touch()
                tracker.register(task)
                tracker.start_transfer(task, 1, 5)
            self.clock.advance(1)
            for index, task in enumerate(tasks, 1):
                task.temp_path.write_bytes(b"x" * (index * MIB))

            output = io.StringIO()
            renderer = LaspProgressRenderer(
                tracker,
                LaspRequestLimiter(0),
                mock.Mock(spec=logging.Logger),
                stream=output,
                is_tty=True,
            )
            renderer.render_once()
            text = output.getvalue()

            self.assertIn("LASP downloads [4/4 active]", text)
            self.assertIn("Total current throughput: 10.0 MB/s", text)
            for index in range(1, 5):
                self.assertIn(f"mms{index}.cdf", text)
                self.assertIn(f"{index}.0 MB/s", text)

    def test_non_tty_emits_no_ansi_cursor_sequences(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "log-safe.cdf")
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.touch()
            tracker = self.tracker()
            tracker.register(task)
            tracker.start_transfer(task, 1, 5)
            output = io.StringIO()
            renderer = LaspProgressRenderer(
                tracker,
                LaspRequestLimiter(0),
                mock.Mock(spec=logging.Logger),
                stream=output,
                is_tty=False,
            )

            renderer.render_once()

            self.assertNotIn("\x1b[", output.getvalue())
            self.assertEqual(1, len(output.getvalue().splitlines()))

    def test_tty_dashboard_explains_global_429_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "waiting.cdf")
            tracker = self.tracker()
            tracker.register(task)
            tracker.waiting_for_limiter(task, 2, 5)
            limiter = LaspRequestLimiter(0, monotonic=self.clock.monotonic)
            limiter.record_429("30")
            output = io.StringIO()
            renderer = LaspProgressRenderer(
                tracker,
                limiter,
                mock.Mock(spec=logging.Logger),
                stream=output,
                is_tty=True,
            )

            renderer.render_once()

            text = output.getvalue()
            self.assertIn("Global cooldown: 30s remaining (Reason: HTTP 429)", text)
            self.assertIn("waiting for LASP cooldown", text)
            self.assertIn("1 queued/retrying task(s)", text)

    def test_execute_downloads_wires_workers_to_one_non_tty_renderer(self) -> None:
        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            part_path.write_bytes(CDF_PAYLOAD)
            header_path.write_text(
                "HTTP/1.1 200 OK\r\n"
                'ETag: "v1"\r\n'
                f"Content-Length: {len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "CURL_HTTP_CODE:200", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            task = make_task(root, "wired.cdf", total=len(CDF_PAYLOAD))
            raw = dict(DEFAULT_TREE_OPTIONS)
            raw.update(
                {
                    "download_dir": str(root),
                    "max_concurrent": 5,
                    "max_retries": 1,
                    "progress": True,
                    "lasp_min_request_interval_seconds": 0,
                }
            )
            options = validate_options(raw)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), mock.patch.object(
                downloads.shutil, "which", return_value="/usr/bin/curl"
            ), mock.patch.object(downloads, "_run_curl_process", side_effect=fake_run):
                summary = downloads.execute_downloads(
                    [task],
                    options,
                    mock.Mock(),
                    mock.Mock(spec=logging.Logger),
                    lasp_limiter=LaspRequestLimiter(0),
                )

            self.assertEqual(1, summary.downloaded)
            self.assertIn("LASP worker start: wired.cdf", output.getvalue())
            self.assertIn("✓ wired.cdf", output.getvalue())
            self.assertNotIn("\x1b[", output.getvalue())
