from __future__ import annotations

import contextlib
import io
import logging
import re
import tempfile
from pathlib import Path
from unittest import mock

import downloads
from core import DEFAULT_TREE_OPTIONS, DownloadTask, validate_options
from lasp_limiter import LaspRequestLimiter
from lasp_progress import (
    LASP_PROGRESS_REFRESH_INTERVAL_SECONDS,
    LASP_PROGRESS_SAMPLE_INTERVAL_SECONDS,
    LaspProgressRenderer,
    LaspProgressTracker,
    _display_width,
)
from tests.support import OfflineTestCase


MIB = 1024 * 1024
CDF_PAYLOAD = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def rendered_lines(value: str) -> list[str]:
    return [ANSI_RE.sub("", line) for line in value.replace("\r", "").splitlines()]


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

    def test_terminal_rendering_is_slower_than_speed_sampling(self) -> None:
        self.assertEqual(1.5, LASP_PROGRESS_REFRESH_INTERVAL_SECONDS)
        self.assertEqual(0.5, LASP_PROGRESS_SAMPLE_INTERVAL_SECONDS)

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

    def test_tty_dashboard_is_five_single_line_rows_with_required_header(self) -> None:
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
            lines = rendered_lines(text)

            self.assertEqual(5, len(lines))
            self.assertIn("完成 0/4", lines[0])
            self.assertIn("活跃 4/4", lines[0])
            self.assertIn("总速 10.0 MB/s", lines[0])
            for index in range(1, 5):
                self.assertIn(f"[{index}] mms{index}.cdf", lines[index])
                self.assertIn(f"{index}.0 MB/s", lines[index])
            self.assertNotIn("\x1b[2J", text)
            self.assertNotIn("\x1b[J", text)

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

            lines = rendered_lines(output.getvalue())
            self.assertEqual(5, len(lines))
            self.assertIn("活跃 1/4", lines[0])
            self.assertIn("等待 429 cooldown 30s", lines[1])

    def test_planned_downloaded_skipped_and_queue_counts_are_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            downloaded = make_task(root, "downloaded.cdf", total=2 * MIB)
            skipped = make_task(root, "skipped.cdf", total=3 * MIB)
            for task in (downloaded, skipped):
                task.local_path.parent.mkdir(parents=True, exist_ok=True)
            tracker = LaspProgressTracker(
                planned_total=10,
                downloaded=2,
                skipped=3,
                monotonic=self.clock.monotonic,
            )
            tracker.register(downloaded)
            tracker.register(skipped)
            downloaded.temp_path.touch()
            tracker.start_transfer(downloaded, 1, 5)
            self.clock.advance(1)
            downloaded.local_path.write_bytes(b"x" * (2 * MIB))
            tracker.completed(downloaded)
            skipped.local_path.write_bytes(b"x" * (3 * MIB))
            tracker.skipped(skipped, 3 * MIB)

            output = io.StringIO()
            renderer = LaspProgressRenderer(
                tracker,
                LaspRequestLimiter(0),
                mock.Mock(spec=logging.Logger),
                stream=output,
                is_tty=True,
            )
            renderer.render_once()
            lines = rendered_lines(output.getvalue())
            header = lines[-5]

            self.assertIn("完成 7/10", header)
            self.assertIn("新下载 3", header)
            self.assertIn("已存在 4", header)
            self.assertIn("队列 3", header)
            skip_log = next(line for line in lines if line.startswith("↷"))
            self.assertEqual("↷ 已存在  skipped.cdf — 3.0 MB", skip_log)
            self.assertNotRegex(skip_log, r"\[\d+/\d+\]")

    def test_completion_log_has_size_and_resume_aware_average_without_elapsed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "resume-done.cdf", total=10 * MIB)
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.write_bytes(b"x" * (4 * MIB))
            tracker = self.tracker()
            tracker.register(task)
            tracker.start_transfer(task, 1, 5)
            self.clock.advance(2)
            task.temp_path.write_bytes(b"x" * (10 * MIB))
            task.temp_path.replace(task.local_path)
            tracker.sample()
            tracker.completed(task)
            output = io.StringIO()
            renderer = LaspProgressRenderer(
                tracker,
                LaspRequestLimiter(0),
                mock.Mock(spec=logging.Logger),
                stream=output,
                is_tty=False,
            )

            renderer.render_once()

            completion = next(line for line in output.getvalue().splitlines() if line.startswith("✓"))
            self.assertEqual("✓ resume-done.cdf — 10.0 MB, avg 3.0 MB/s", completion)
            self.assertNotRegex(completion, r"\d+\.\d+s$")

    def test_long_file_name_never_exceeds_terminal_width(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            name = "mms1_edp_brst_l2_dce_20200803012033_v3.0.1.cdf"
            task = make_task(Path(temp_dir), name)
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
                is_tty=True,
                terminal_width=lambda: 72,
            )

            renderer.render_once()

            lines = rendered_lines(output.getvalue())
            self.assertTrue(all(_display_width(line) < 72 for line in lines))
            self.assertIn("mms1_edp", lines[1])
            self.assertIn("v3.0.1.cdf", lines[1])

    def test_active_slots_stay_stable_when_a_slot_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tasks = [make_task(root, f"file-{index}.cdf") for index in range(1, 6)]
            tracker = self.tracker()
            for task in tasks:
                task.temp_path.parent.mkdir(parents=True, exist_ok=True)
                task.temp_path.touch()
                tracker.register(task)
            for task in tasks[:4]:
                tracker.start_transfer(task, 1, 5)
            before = {item.file_name: item.slot for item in tracker.snapshots()}
            tasks[1].local_path.write_bytes(b"x" * (20 * MIB))
            tracker.completed(tasks[1])
            tracker.start_transfer(tasks[4], 1, 5)
            after = {item.file_name: item.slot for item in tracker.snapshots()}

            self.assertEqual(1, after["file-1.cdf"])
            self.assertEqual(3, after["file-3.cdf"])
            self.assertEqual(4, after["file-4.cdf"])
            self.assertEqual(before["file-2.cdf"], after["file-5.cdf"])

    def test_identical_tty_frame_is_not_written_twice(self) -> None:
        tracker = LaspProgressTracker(planned_total=1, monotonic=self.clock.monotonic)
        output = io.StringIO()
        renderer = LaspProgressRenderer(
            tracker,
            LaspRequestLimiter(0),
            mock.Mock(spec=logging.Logger),
            stream=output,
            is_tty=True,
        )
        renderer.render_once()
        first = output.getvalue()
        renderer.render_once()
        self.assertEqual(first, output.getvalue())

    def test_tty_event_is_inserted_above_dashboard_without_full_clear(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = make_task(Path(temp_dir), "event.cdf", total=2 * MIB)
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
                is_tty=True,
            )
            renderer.render_once()
            before = len(output.getvalue())
            self.clock.advance(1)
            task.temp_path.write_bytes(b"x" * (2 * MIB))
            task.temp_path.replace(task.local_path)
            tracker.completed(task)

            renderer.render_once()

            update = output.getvalue()[before:]
            self.assertTrue(update.startswith("\x1b[5A"))
            self.assertIn("✓ event.cdf — 2.0 MB, avg 2.0 MB/s", update)
            self.assertIn("\x1b[K", update)
            self.assertNotIn("\x1b[J", update)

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
