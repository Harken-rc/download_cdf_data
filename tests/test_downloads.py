from __future__ import annotations

import inspect
import logging
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import downloads
from core import DEFAULT_TREE_OPTIONS, validate_options
from downloads import (
    DownloadSourceUnavailable,
    DownloadTask,
    LocalFileError,
    TransientDownloadError,
    build_tasks,
    download_from_url,
    execute_downloads,
    size_matches,
)
from lasp_limiter import LaspCooldown, LaspRequestLimiter

from tests.support import LocalHTTPServer, OfflineTestCase, send_response


# A CDF 3.x signature followed by inert payload.  The downloader only needs a
# cheap file-type sanity check; scientific validation belongs to CDF tooling.
CDF_PAYLOAD = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)


class DownloadIntegrityTests(OfflineTestCase):
    def make_options(self, download_dir: Path, *, retries: int = 1, overwrite: bool = True):
        raw = dict(DEFAULT_TREE_OPTIONS)
        raw.update(
            {
                "download_dir": str(download_dir),
                "source_priority": ["cdaweb", "official"],
                "max_concurrent": 1,
                "max_retries": retries,
                "timeout_seconds": 2,
                "confirm_before_download": False,
                "resume": True,
                "overwrite_lower_version": overwrite,
                "progress": False,
                "cache_remote_listing": True,
                "lasp_min_request_interval_seconds": 0,
            }
        )
        return validate_options(raw)

    def make_task(
        self,
        root: Path,
        url: str,
        *,
        local_path: Path | None = None,
        source: str = "cdaweb",
        mission: str = "mms",
    ):
        local_path = local_path or root / "mms" / "mms1" / "data.cdf"
        values = {
            "source": source,
            "mission": mission,
            "spacecraft": "mms1",
            "user_path": "mms/mms1/fpi/brst/l2/2024/01",
            "resolved_remote_dir": url.rsplit("/", 1)[0] + "/",
            "remote_url": url,
            "local_path": local_path,
            "temp_path": local_path.with_name(local_path.name + ".part"),
            "file_name": local_path.name,
            "year": "2024",
            "month": "01",
            "version_text": "1.0.0",
            "version": (1, 0, 0),
            "size": None,
            "logical_key": ("mms", "mms1", "data"),
            "action": "download",
        }
        parameters = inspect.signature(DownloadTask).parameters
        return DownloadTask(**{key: value for key, value in values.items() if key in parameters})

    def run_download(self, task, options, *, expected_size=None, attempts=None, lasp_limiter=None):
        if task.source == "official" and task.mission.lower() == "mms" and lasp_limiter is None:
            lasp_limiter = LaspRequestLimiter(0)
        return download_from_url(
            task,
            task.remote_url,
            expected_size,
            task.source,
            options,
            mock.Mock(),
            mock.Mock(spec=logging.Logger),
            attempt_limit=attempts,
            lasp_limiter=lasp_limiter,
        )

    def write_resumable_part(self, task, payload: bytes, validator: str = '"v1"') -> None:
        task.temp_path.parent.mkdir(parents=True, exist_ok=True)
        task.temp_path.write_bytes(payload)
        downloads._write_resume_metadata(task.temp_path, task.remote_url, "ETag", validator)

    def test_unknown_size_zero_byte_file_is_not_complete(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "empty.cdf"
            path.touch()
            self.assertFalse(size_matches(path, None))

    def test_bad_magic_is_not_complete_even_when_size_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "not-really-data.cdf"
            path.write_bytes(b"this is an HTML error document")
            self.assertFalse(size_matches(path, None))
            self.assertFalse(size_matches(path, path.stat().st_size))

    def test_build_tasks_does_not_skip_unknown_size_zero_byte_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            rel_path = Path("mms/mms1/fpi/brst/l2/2024/01/data.cdf")
            local_path = root / rel_path
            local_path.parent.mkdir(parents=True)
            local_path.touch()
            remote = SimpleNamespace(
                source="cdaweb",
                mission="mms",
                spacecraft="mms1",
                user_path="mms/mms1/fpi/brst/l2/2024/01",
                resolved_remote_dir="https://example.invalid/",
                remote_url="https://example.invalid/data.cdf",
                local_rel_path=rel_path,
                file_name="data.cdf",
                year="2024",
                month="01",
                version_text=None,
                version=None,
                size=None,
                logical_key=(*rel_path.parent.parts, "data"),
            )

            tasks, plan = build_tasks([remote], self.make_options(root))

            self.assertEqual("download", tasks[0].action)
            self.assertEqual(1, plan.need_download)
            self.assertEqual(0, plan.skipped_existing)

    def test_version_planning_covers_same_newer_and_lower_policy(self) -> None:
        remote_rel = Path("mms/mms1/fpi/brst/l2/2024/01/data_v1.0.0.cdf")
        logical_key = (*remote_rel.parent.parts, "data")
        remote = SimpleNamespace(
            source="cdaweb",
            mission="mms",
            spacecraft="mms1",
            user_path="mms/mms1/fpi/brst/l2/2024/01",
            resolved_remote_dir="https://example.invalid/",
            remote_url="https://example.invalid/data_v1.0.0.cdf",
            local_rel_path=remote_rel,
            file_name=remote_rel.name,
            year="2024",
            month="01",
            version_text="1.0.0",
            version=(1, 0, 0),
            size=len(CDF_PAYLOAD),
            logical_key=logical_key,
        )
        cases = (
            ("data_v1.0.0.cdf", True, "skip", "same"),
            ("data_v2.0.0.cdf", True, "skip", "newer"),
            ("data_v0.9.0.cdf", True, "download", "update"),
            ("data_v0.9.0.cdf", False, "skip", "policy"),
        )
        for local_name, overwrite, expected_action, label in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                local_path = root / remote_rel.parent / local_name
                local_path.parent.mkdir(parents=True)
                local_path.write_bytes(CDF_PAYLOAD)
                tasks, plan = build_tasks([remote], self.make_options(root, overwrite=overwrite))
                self.assertEqual(expected_action, tasks[0].action)
                if label == "update":
                    self.assertEqual(1, plan.need_update)
                    self.assertEqual((local_path,), tuple(item.path for item in tasks[0].replace_candidates))
                if label == "policy":
                    self.assertEqual(1, plan.skipped_lower_version_policy)

    def test_200_uses_content_length_and_atomically_commits(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)

            written = self.run_download(task, options, expected_size=None)

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            self.assertFalse(task.temp_path.exists())

    def test_known_listing_size_must_match_200_content_length(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            with self.assertRaises(RuntimeError):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD) + 1, attempts=1)
            self.assertFalse(task.local_path.exists())

    def test_truncated_200_response_is_not_committed(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD[:8], content_length=len(CDF_PAYLOAD))
            handler.close_connection = True

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)

            with self.assertRaises(RuntimeError):
                self.run_download(task, options, expected_size=None, attempts=1)

            self.assertFalse(task.local_path.exists())

    def test_200_without_content_length_commits_valid_nonempty_file_at_eof(self) -> None:
        def callback(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(CDF_PAYLOAD)
            handler.wfile.flush()
            handler.close_connection = True

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)

            written = self.run_download(task, options, expected_size=None, attempts=1)

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_valid_206_appends_only_the_requested_segment(self) -> None:
        ranges: list[str | None] = []

        def callback(handler):
            ranges.append(handler.headers.get("Range"))
            send_response(
                handler,
                206,
                CDF_PAYLOAD[8:],
                extra_headers={
                    "Content-Range": f"bytes 8-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}",
                    "ETag": '"v1"',
                },
            )

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, CDF_PAYLOAD[:8])

            written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)

            self.assertEqual(["bytes=8-"], ranges)
            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_range_request_receiving_200_overwrites_old_part(self) -> None:
        ranges: list[str | None] = []

        def callback(handler):
            ranges.append(handler.headers.get("Range"))
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, b"old-part")

            self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)

            self.assertEqual(["bytes=8-"], ranges)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_missing_or_malformed_content_range_is_rejected_before_write(self) -> None:
        for header in (None, "garbage", "bytes 8-31/*", "bytes 8-30/32"):
            with self.subTest(content_range=header):
                def callback(handler, header=header):
                    extra = {"ETag": '"v1"'}
                    if header is not None:
                        extra["Content-Range"] = header
                    send_response(handler, 206, CDF_PAYLOAD[8:], extra_headers=extra)

                with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
                    root = Path(temp_dir)
                    options = self.make_options(root)
                    task = self.make_task(root, server.url)
                    self.write_resumable_part(task, CDF_PAYLOAD[:8])

                    with self.assertRaises(RuntimeError):
                        self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)

                    self.assertEqual(CDF_PAYLOAD[:8], task.temp_path.read_bytes())
                    self.assertFalse(task.local_path.exists())

    def test_wrong_content_range_is_not_appended(self) -> None:
        requests: list[str | None] = []

        def callback(handler):
            requests.append(handler.headers.get("Range"))
            send_response(
                handler,
                206,
                CDF_PAYLOAD[8:],
                extra_headers={
                    "Content-Range": f"bytes 0-{len(CDF_PAYLOAD) - 9}/{len(CDF_PAYLOAD)}",
                    "ETag": '"v1"',
                },
            )

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, CDF_PAYLOAD[:8])

            with self.assertRaises(RuntimeError):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)

            self.assertEqual(["bytes=8-"], requests)
            self.assertEqual(CDF_PAYLOAD[:8], task.temp_path.read_bytes())
            self.assertFalse(task.local_path.exists())

    def test_416_discards_part_then_retries_from_zero(self) -> None:
        ranges: list[str | None] = []

        def callback(handler):
            range_header = handler.headers.get("Range")
            ranges.append(range_header)
            if range_header:
                send_response(handler, 416, b"")
            else:
                send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, b"stale-part")

            with mock.patch.object(downloads, "retry_wait", return_value=0), mock.patch.object(
                downloads.time, "sleep", return_value=None
            ):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=2)

            self.assertEqual(["bytes=10-", None], ranges)
            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_corrupt_partial_file_restarts_after_failed_resume_validation(self) -> None:
        ranges = []

        def callback(handler):
            range_header = handler.headers.get("Range")
            ranges.append(range_header)
            if range_header:
                start = int(range_header.removeprefix("bytes=").removesuffix("-"))
                body = CDF_PAYLOAD[start:]
                send_response(
                    handler,
                    206,
                    body,
                    extra_headers={
                        "Content-Range": f"bytes {start}-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}",
                        "ETag": '"v1"',
                    },
                )
            else:
                send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, b"not-cdf!")
            with mock.patch.object(downloads, "retry_wait", return_value=0):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=2)
            self.assertEqual(["bytes=8-", None], ranges)
            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_changed_etag_cannot_mix_an_old_valid_prefix_with_a_new_object(self) -> None:
        old_payload = CDF_PAYLOAD[:8] + (b"O" * (len(CDF_PAYLOAD) - 8))
        requests = []

        def callback(handler):
            range_header = handler.headers.get("Range")
            requests.append((range_header, handler.headers.get("If-Range")))
            if range_header:
                start = int(range_header.removeprefix("bytes=").removesuffix("-"))
                send_response(
                    handler,
                    206,
                    CDF_PAYLOAD[start:],
                    extra_headers={
                        "Content-Range": f"bytes {start}-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}",
                        "ETag": '"new"',
                    },
                )
            else:
                send_response(handler, 200, CDF_PAYLOAD, extra_headers={"ETag": '"new"'})

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, old_payload[:16], validator='"old"')
            with mock.patch.object(downloads, "retry_wait", return_value=0):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=2)
            self.assertEqual([("bytes=16-", '"old"'), (None, None)], requests)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_part_without_validator_metadata_is_not_resumed(self) -> None:
        ranges = []

        def callback(handler):
            ranges.append(handler.headers.get("Range"))
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.write_bytes(CDF_PAYLOAD[:16])
            self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)
            self.assertEqual([None], ranges)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_new_validator_is_never_paired_with_old_bytes_if_truncation_fails(self) -> None:
        requests = []

        def callback(handler):
            requests.append((handler.headers.get("Range"), handler.headers.get("If-Range")))
            send_response(handler, 200, CDF_PAYLOAD, extra_headers={"ETag": '"v2"'})

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            self.write_resumable_part(task, CDF_PAYLOAD[:16], validator='"v1"')

            real_open = Path.open
            failed_once = False

            def fail_first_part_open(path, *args, **kwargs):
                nonlocal failed_once
                if path == task.temp_path and not failed_once:
                    failed_once = True
                    raise PermissionError("simulated file lock")
                return real_open(path, *args, **kwargs)

            with mock.patch.object(Path, "open", autospec=True, side_effect=fail_first_part_open):
                with self.assertRaises(LocalFileError):
                    self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)
            self.assertFalse(task.temp_path.exists())

            self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)
            self.assertEqual([("bytes=16-", '"v1"'), (None, None)], requests)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_html_and_json_error_documents_are_rejected(self) -> None:
        cases = (
            ("text/html; charset=utf-8", b"<html>not a CDF</html>"),
            ("application/json", b'{"error":"not found"}'),
        )
        for content_type, body in cases:
            with self.subTest(content_type=content_type):
                def callback(handler, content_type=content_type, body=body):
                    send_response(handler, 200, body, content_type=content_type)

                with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
                    root = Path(temp_dir)
                    options = self.make_options(root)
                    task = self.make_task(root, server.url)
                    with self.assertRaises(RuntimeError):
                        self.run_download(task, options, expected_size=None, attempts=1)
                    self.assertFalse(task.local_path.exists())

    def test_arbitrary_nonempty_data_file_is_structurally_valid(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "omni_min198101.asc"
            path.write_bytes(b"1981 1 1 00 00 1.25\n")
            self.assertTrue(size_matches(path, path.stat().st_size))

    def test_explicit_html_document_accepts_html_content_type(self) -> None:
        body = b"<html><body>dataset notes</body></html>"

        def callback(handler):
            send_response(handler, 200, body, content_type="text/html; charset=utf-8")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url, local_path=root / "ace" / "documents" / "notes.html")
            self.run_download(task, options, expected_size=len(body), attempts=1)
            self.assertEqual(body, task.local_path.read_bytes())

    def test_download_path_must_remain_below_configured_root(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            temp = Path(temp_dir)
            root = temp / "downloads"
            outside = temp / "escaped.cdf"
            options = self.make_options(root)
            task = self.make_task(root, server.url, local_path=outside)

            with self.assertRaises((RuntimeError, ValueError)):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)

            self.assertFalse(outside.exists())

    def test_local_write_error_is_not_retried(self) -> None:
        requests = 0

        def callback(handler):
            nonlocal requests
            requests += 1
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root, retries=3)
            task = self.make_task(root, server.url)
            with mock.patch.object(Path, "open", side_effect=PermissionError("read-only filesystem")):
                with self.assertRaises(LocalFileError):
                    self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=3)
            self.assertEqual(1, requests)

    def test_threaded_executor_records_a_verified_download(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            summary = execute_downloads(
                [task],
                options,
                mock.Mock(),
                mock.Mock(spec=logging.Logger),
            )
            self.assertEqual(1, summary.total)
            self.assertEqual(1, summary.downloaded)
            self.assertEqual(0, summary.failed)
            self.assertEqual(len(CDF_PAYLOAD), summary.bytes_written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_threaded_executor_runs_four_lasp_curls_but_never_five(self) -> None:
        active = 0
        peak_active = 0
        active_lock = threading.Lock()
        four_active = threading.Event()

        def fake_run(args, _cancel_event):
            nonlocal active, peak_active
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            with active_lock:
                active += 1
                peak_active = max(peak_active, active)
                if active == 4:
                    four_active.set()
            try:
                if not four_active.wait(1):
                    raise AssertionError("four LASP curl transfers never overlapped")
                part_path.write_bytes(CDF_PAYLOAD)
                header_path.write_text(
                    "HTTP/1.1 200 OK\r\n"
                    'ETag: "v1"\r\n'
                    f"Content-Length: {len(CDF_PAYLOAD)}\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return 0, "CURL_HTTP_CODE:200", "", False
            finally:
                with active_lock:
                    active -= 1

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw = dict(DEFAULT_TREE_OPTIONS)
            raw.update(
                {
                    "download_dir": str(root),
                    "source_priority": ["official", "cdaweb"],
                    "max_concurrent": 5,
                    "max_retries": 1,
                    "timeout_seconds": 2,
                    "confirm_before_download": False,
                    "resume": True,
                    "overwrite_lower_version": True,
                    "progress": False,
                    "cache_remote_listing": True,
                    "lasp_min_request_interval_seconds": 0,
                }
            )
            options = validate_options(raw)
            tasks = [
                self.make_task(
                    root,
                    f"https://lasp.example/file-{index}.cdf",
                    local_path=root / "mms" / f"file-{index}.cdf",
                    source="official",
                )
                for index in range(5)
            ]
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ):
                summary = execute_downloads(
                    tasks,
                    options,
                    mock.Mock(),
                    mock.Mock(spec=logging.Logger),
                    lasp_limiter=LaspRequestLimiter(0),
                )

        self.assertEqual(5, summary.downloaded)
        self.assertEqual(4, peak_active)

    def test_exhausted_transient_failure_requests_a_month_source_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://example.invalid/data.cdf")
            with mock.patch.object(downloads, "download_from_url", side_effect=TransientDownloadError("timeout")):
                with self.assertRaises(DownloadSourceUnavailable) as caught:
                    execute_downloads(
                        [task], options, mock.Mock(), mock.Mock(spec=logging.Logger), label="2024-01"
                    )
            self.assertEqual("cdaweb", caught.exception.source)

    def test_partial_file_bound_to_an_old_source_is_restarted_on_a_new_source(self) -> None:
        requests = []

        def callback(handler):
            requests.append(handler.headers.get("Range"))
            send_response(handler, 200, CDF_PAYLOAD, extra_headers={"ETag": '"new-source"'})

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url)
            task.temp_path.parent.mkdir(parents=True, exist_ok=True)
            task.temp_path.write_bytes(CDF_PAYLOAD[:16])
            downloads._write_resume_metadata(
                task.temp_path,
                "https://old-source.invalid/data.cdf",
                "ETag",
                '"old-source"',
            )

            self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=1)

            self.assertEqual([None], requests)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_403_and_404_are_permanent_and_are_not_retried(self) -> None:
        for status in (403, 404):
            with self.subTest(status=status):
                request_count = 0

                def callback(handler, status=status):
                    nonlocal request_count
                    request_count += 1
                    send_response(handler, status, b"")

                with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
                    root = Path(temp_dir)
                    options = self.make_options(root, retries=3)
                    task = self.make_task(root, server.url)

                    with self.assertRaises(RuntimeError):
                        self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=3)

                    self.assertEqual(1, request_count)

    def test_5xx_is_retried_and_can_then_succeed(self) -> None:
        for status in (503, 520):
            with self.subTest(status=status):
                request_count = 0

                def callback(handler, status=status):
                    nonlocal request_count
                    request_count += 1
                    if request_count == 1:
                        send_response(handler, status, b"")
                    else:
                        send_response(handler, 200, CDF_PAYLOAD)

                with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
                    root = Path(temp_dir)
                    options = self.make_options(root, retries=2)
                    task = self.make_task(root, server.url)
                    with mock.patch.object(downloads, "retry_wait", return_value=0):
                        written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD), attempts=2)

                    self.assertEqual(2, request_count)
                    self.assertEqual(len(CDF_PAYLOAD), written)

    def test_invalid_retry_after_falls_back_to_nonnegative_backoff(self) -> None:
        for value in ("-1", "nan", "inf", "not-a-number"):
            with self.subTest(value=value):
                self.assertGreaterEqual(downloads.retry_wait(1, value), 0)

    def test_curl_header_parser_uses_only_the_final_response_block(self) -> None:
        raw_headers = (
            "HTTP/1.1 200 Connection established\r\n"
            'ETag: "proxy"\r\n\r\n'
            "HTTP/1.1 302 Found\r\n"
            'ETag: "redirect"\r\n'
            "Location: /data.cdf\r\n\r\n"
            "HTTP/1.1 103 Early Hints\r\n"
            'ETag: "early"\r\n\r\n'
            "HTTP/2 200 OK\r\n"
            'ETag: "final"\r\n'
            f"Content-Length: {len(CDF_PAYLOAD)}\r\n\r\n"
        )
        blocks = downloads._parse_curl_header_blocks(raw_headers)
        final_block = downloads._select_final_curl_header_block(blocks, 200)

        self.assertIsNotNone(final_block)
        self.assertEqual(200, final_block[0])
        self.assertEqual(("ETag", '"final"'), downloads._curl_response_validator(final_block[1]))

    def test_curl_header_parser_does_not_fall_back_to_an_earlier_success(self) -> None:
        raw_headers = (
            "HTTP/1.1 200 OK\r\n"
            'ETag: "old-success"\r\n\r\n'
            "HTTP/1.1 503 Service Unavailable\r\n"
            'ETag: "error-response"\r\n\r\n'
        )
        blocks = downloads._parse_curl_header_blocks(raw_headers)
        final_block = downloads._select_final_curl_header_block(blocks, 503)

        self.assertIsNotNone(final_block)
        self.assertEqual(503, final_block[0])
        self.assertEqual("\"error-response\"", final_block[1]["etag"])
        self.assertIsNone(downloads._select_final_curl_header_block(blocks, 200))

    def test_mms_official_uses_one_attempt_per_curl_process(self) -> None:
        captured: list[str] = []

        def fake_run(args, _cancel_event):
            captured.extend(args)
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            part_path.write_bytes(CDF_PAYLOAD)
            header_path.write_text(
                "HTTP/1.1 200 OK\r\n"
                'ETag: "final"\r\n'
                f"Content-Length: {len(CDF_PAYLOAD)}\r\n"
                "Content-Type: application/octet-stream\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "\nCURL_HTTP_CODE:200\n", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=5)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

        self.assertEqual(len(CDF_PAYLOAD), written)
        self.assertEqual("/usr/bin/curl", captured[0])
        self.assertEqual("--disable", captured[1])
        for option in (
            "--location",
            "--fail",
            "--continue-at",
            "--connect-timeout",
            "--retry",
            "--speed-limit",
            "--speed-time",
        ):
            self.assertIn(option, captured)
        self.assertEqual("0", captured[captured.index("--retry") + 1])
        self.assertEqual("20480", captured[captured.index("--speed-limit") + 1])
        self.assertEqual("120", captured[captured.index("--speed-time") + 1])
        self.assertNotIn("--user-agent", captured)
        self.assertNotIn("--http1.1", captured)

    def test_curl_process_uses_argument_list_and_terminates_when_cancelled(self) -> None:
        cancel_event = threading.Event()

        class FakeProcess:
            def __init__(self):
                self.returncode = None
                self.terminated = False

            def communicate(self, timeout=None):
                if not self.terminated:
                    cancel_event.set()
                    raise subprocess.TimeoutExpired(["curl"], timeout)
                return "", "cancelled"

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True
                self.returncode = -15

            def kill(self):
                self.returncode = -9

        process = FakeProcess()
        with mock.patch.object(downloads.subprocess, "Popen", return_value=process) as popen:
            returncode, _stdout, _stderr, interrupted = downloads._run_curl_process(
                ["/usr/bin/curl", "https://example.invalid/data.cdf"], cancel_event
            )

        positional, keyword = popen.call_args
        self.assertIsInstance(positional[0], list)
        self.assertIs(False, keyword["shell"])
        self.assertTrue(process.terminated)
        self.assertTrue(interrupted)
        self.assertEqual(-15, returncode)

    def test_curl_process_is_killed_if_terminate_does_not_finish(self) -> None:
        class StubbornProcess:
            def __init__(self):
                self.returncode = None
                self.terminated = False
                self.killed = False

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True
                self.returncode = -9

            def communicate(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(["curl"], timeout)
                return "", "killed"

        process = StubbornProcess()
        stdout, stderr = downloads._stop_curl_process(process)

        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)
        self.assertEqual(("", "killed"), (stdout, stderr))

    def test_missing_system_curl_is_a_local_error_and_preserves_part(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:8])

            with mock.patch.object(downloads.shutil, "which", return_value=None), self.assertRaises(
                LocalFileError
            ) as caught:
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(
                "MMS SDC (LASP) 文件传输需要系统 curl，但当前 PATH 中未找到 curl",
                str(caught.exception),
            )
            self.assertEqual(CDF_PAYLOAD[:8], task.temp_path.read_bytes())

    def test_missing_system_curl_does_not_request_source_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")

            with mock.patch.object(downloads.shutil, "which", return_value=None), self.assertRaises(
                LocalFileError
            ):
                execute_downloads(
                    [task],
                    options,
                    mock.Mock(),
                    mock.Mock(spec=logging.Logger),
                    label="2024-01",
                    lasp_limiter=LaspRequestLimiter(0),
                )

    def test_untrusted_part_is_removed_before_curl_starts(self) -> None:
        part_existed_when_curl_started = True
        captured: list[str] = []

        def fake_run(args, _cancel_event):
            nonlocal part_existed_when_curl_started
            captured.extend(args)
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            part_existed_when_curl_started = part_path.exists()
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
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            task.temp_path.parent.mkdir(parents=True)
            task.temp_path.write_bytes(CDF_PAYLOAD[:8])
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

        self.assertFalse(part_existed_when_curl_started)
        self.assertNotIn("--header", captured)

    def test_redirect_validator_is_not_written_to_part_metadata(self) -> None:
        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            part_path.write_bytes(CDF_PAYLOAD[:16])
            header_path.write_text(
                "HTTP/1.1 302 Found\r\n"
                'ETag: "redirect"\r\n'
                "Location: /final.cdf\r\n\r\n"
                "HTTP/1.1 200 OK\r\n"
                'ETag: "final"\r\n'
                f"Content-Length: {len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 18, "CURL_HTTP_CODE:200", "partial transfer", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/start", source="official")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), self.assertRaises(TransientDownloadError):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            metadata = downloads._load_resume_metadata(task.temp_path, task.remote_url)
            self.assertEqual(("ETag", '"final"'), metadata)
            self.assertEqual(CDF_PAYLOAD[:16], task.temp_path.read_bytes())

    def test_curl_interrupt_preserves_a_valid_resumable_part(self) -> None:
        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            part_path.write_bytes(CDF_PAYLOAD[:16])
            header_path.write_text(
                "HTTP/1.1 206 Partial Content\r\n"
                'ETag: "v1"\r\n'
                f"Content-Range: bytes 8-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return -15, "", "", True

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:8])
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), self.assertRaises(KeyboardInterrupt):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(CDF_PAYLOAD[:16], task.temp_path.read_bytes())
            self.assertEqual(("ETag", '"v1"'), downloads._load_resume_metadata(task.temp_path, task.remote_url))

    def test_curl_416_restarts_only_once_with_python_retry_budget(self) -> None:
        retry_counts: list[str] = []
        resume_headers: list[bool] = []

        def fake_run(args, _cancel_event):
            retry_counts.append(args[args.index("--retry") + 1])
            resume_headers.append("--header" in args)
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            if len(retry_counts) == 1:
                header_path.write_text(
                    "HTTP/1.1 416 Range Not Satisfiable\r\nContent-Length: 0\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return 22, "CURL_HTTP_CODE:416", "HTTP 416", False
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
            options = self.make_options(root, retries=3)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:8])
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

        self.assertEqual(len(CDF_PAYLOAD), written)
        self.assertEqual(["0", "0"], retry_counts)
        self.assertEqual([True, False], resume_headers)

    def test_python_retry_resumes_from_progress_added_by_failed_curl(self) -> None:
        starting_sizes: list[int] = []
        retry_counts: list[str] = []
        if_range_headers: list[str | None] = []

        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            starting_sizes.append(part_path.stat().st_size if part_path.exists() else 0)
            retry_counts.append(args[args.index("--retry") + 1])
            if_range_headers.append(
                args[args.index("--header") + 1] if "--header" in args else None
            )
            if len(starting_sizes) == 1:
                part_path.write_bytes(CDF_PAYLOAD[:16])
                header_path.write_text(
                    "HTTP/1.1 200 OK\r\n"
                    'ETag: "v1"\r\n'
                    f"Content-Length: {len(CDF_PAYLOAD)}\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return 28, "CURL_HTTP_CODE:200", "low speed timeout", False
            part_path.write_bytes(CDF_PAYLOAD)
            header_path.write_text(
                "HTTP/1.1 206 Partial Content\r\n"
                'ETag: "v1"\r\n'
                f"Content-Length: {len(CDF_PAYLOAD) - 16}\r\n"
                f"Content-Range: bytes 16-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "CURL_HTTP_CODE:206", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), mock.patch.object(downloads, "retry_wait", return_value=0):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

        self.assertEqual(len(CDF_PAYLOAD), written)
        self.assertEqual([0, 16], starting_sizes)
        self.assertEqual(["0", "0"], retry_counts)
        self.assertEqual([None, 'If-Range: "v1"'], if_range_headers)

    def test_failed_curl_keeps_new_part_length_for_the_next_attempt(self) -> None:
        starting_sizes: list[int] = []

        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            starting_sizes.append(part_path.stat().st_size)
            if len(starting_sizes) == 1:
                part_path.write_bytes(CDF_PAYLOAD[:18])
                header_path.write_text(
                    "HTTP/1.1 206 Partial Content\r\n"
                    'ETag: "v1"\r\n'
                    f"Content-Length: {len(CDF_PAYLOAD) - 10}\r\n"
                    f"Content-Range: bytes 10-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return 28, "CURL_HTTP_CODE:206", "timeout", False
            part_path.write_bytes(CDF_PAYLOAD)
            header_path.write_text(
                "HTTP/1.1 206 Partial Content\r\n"
                'ETag: "v1"\r\n'
                f"Content-Length: {len(CDF_PAYLOAD) - 18}\r\n"
                f"Content-Range: bytes 18-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "CURL_HTTP_CODE:206", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:10])
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), mock.patch.object(downloads, "retry_wait", return_value=0):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

        self.assertEqual(len(CDF_PAYLOAD), written)
        self.assertEqual([10, 18], starting_sizes)

    def test_http_429_does_not_delete_a_trusted_part(self) -> None:
        limiter = mock.Mock(spec=LaspRequestLimiter)
        limiter.record_429.return_value = LaspCooldown(
            30.0,
            None,
            False,
            datetime(2026, 9, 2, 13, 0, 30, tzinfo=timezone.utc),
            1,
        )

        def fake_run(args, _cancel_event):
            header_path = Path(args[args.index("--dump-header") + 1])
            header_path.write_text(
                "HTTP/1.1 429 Too Many Requests\r\nContent-Length: 0\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 22, "CURL_HTTP_CODE:429", "HTTP 429", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:10])
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), self.assertRaises(TransientDownloadError):
                self.run_download(
                    task,
                    options,
                    expected_size=len(CDF_PAYLOAD),
                    lasp_limiter=limiter,
                )
            self.assertEqual(CDF_PAYLOAD[:10], task.temp_path.read_bytes())
            self.assertEqual(("ETag", '"v1"'), downloads._load_resume_metadata(task.temp_path, task.remote_url))

    def test_429_retry_resumes_from_latest_part_after_global_cooldown(self) -> None:
        clock = [0.0]
        waits: list[float] = []
        starting_sizes: list[int] = []
        if_range_headers: list[str | None] = []

        def monotonic() -> float:
            return clock[0]

        def waiter(delay: float, _cancel_event) -> bool:
            waits.append(delay)
            clock[0] += delay
            return False

        limiter = LaspRequestLimiter(0, monotonic=monotonic, waiter=waiter)

        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            starting_sizes.append(part_path.stat().st_size)
            if_range_headers.append(
                args[args.index("--header") + 1] if "--header" in args else None
            )
            if len(starting_sizes) == 1:
                part_path.write_bytes(CDF_PAYLOAD[:18])
                header_path.write_text(
                    "HTTP/1.1 429 Too Many Requests\r\nContent-Length: 0\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return 22, "CURL_HTTP_CODE:429", "HTTP 429", False
            part_path.write_bytes(CDF_PAYLOAD)
            header_path.write_text(
                "HTTP/1.1 206 Partial Content\r\n"
                'ETag: "v1"\r\n'
                f"Content-Length: {len(CDF_PAYLOAD) - 18}\r\n"
                f"Content-Range: bytes 18-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "CURL_HTTP_CODE:206", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:10])
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ):
                written = self.run_download(
                    task,
                    options,
                    expected_size=len(CDF_PAYLOAD),
                    lasp_limiter=limiter,
                )

        self.assertEqual(len(CDF_PAYLOAD), written)
        self.assertEqual([10, 18], starting_sizes)
        self.assertEqual(['If-Range: "v1"', 'If-Range: "v1"'], if_range_headers)
        self.assertEqual([30.0], waits)

    def test_mms_download_rejects_an_unshared_limiter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            with self.assertRaisesRegex(RuntimeError, "shared LASP limiter"):
                download_from_url(
                    task,
                    task.remote_url,
                    len(CDF_PAYLOAD),
                    task.source,
                    options,
                    mock.Mock(),
                    mock.Mock(spec=logging.Logger),
                )

    def test_python_curl_retry_stops_at_max_attempts(self) -> None:
        retry_counts: list[str] = []

        def fake_run(args, _cancel_event):
            retry_counts.append(args[args.index("--retry") + 1])
            Path(args[args.index("--dump-header") + 1]).write_text("", encoding="iso-8859-1")
            return 28, "CURL_HTTP_CODE:000", "timeout", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=5)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), mock.patch.object(downloads, "retry_wait", return_value=0), self.assertRaises(
                TransientDownloadError
            ):
                self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

        self.assertEqual(["0", "0", "0", "0", "0"], retry_counts)

    def test_python_curl_retry_uses_final_retry_after_header(self) -> None:
        calls = 0
        limiter = mock.Mock(spec=LaspRequestLimiter)
        limiter.record_429.return_value = LaspCooldown(
            7.0,
            "7",
            True,
            datetime(2026, 9, 2, 13, 0, 7, tzinfo=timezone.utc),
            1,
        )

        def fake_run(args, _cancel_event):
            nonlocal calls
            calls += 1
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            if calls == 1:
                header_path.write_text(
                    "HTTP/1.1 429 Too Many Requests\r\n"
                    "Retry-After: 7\r\nContent-Length: 0\r\n\r\n",
                    encoding="iso-8859-1",
                )
                return 22, "CURL_HTTP_CODE:429", "HTTP 429", False
            part_path.write_bytes(CDF_PAYLOAD)
            header_path.write_text(
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(CDF_PAYLOAD)}\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "CURL_HTTP_CODE:200", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ):
                self.run_download(
                    task,
                    options,
                    expected_size=len(CDF_PAYLOAD),
                    lasp_limiter=limiter,
                )

        limiter.record_429.assert_called_once_with("7")
        self.assertEqual(2, limiter.acquire.call_count)
        self.assertEqual(2, limiter.release.call_count)

    def test_curl_nonzero_exit_codes_map_to_existing_error_types(self) -> None:
        self.assertIsInstance(downloads._curl_error(22, 429, ""), TransientDownloadError)
        self.assertIsInstance(downloads._curl_error(22, 503, ""), TransientDownloadError)
        self.assertIsInstance(downloads._curl_error(28, None, "timeout"), TransientDownloadError)
        self.assertIsInstance(downloads._curl_error(22, 404, ""), downloads.PermanentDownloadError)
        self.assertIsInstance(downloads._curl_error(3, None, "bad URL"), downloads.PermanentDownloadError)
        self.assertIsInstance(downloads._curl_error(23, None, "write failed"), LocalFileError)

    def test_complete_existing_cdf_does_not_require_or_start_curl(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            task.local_path.parent.mkdir(parents=True)
            task.local_path.write_bytes(CDF_PAYLOAD)
            with mock.patch.object(downloads.shutil, "which") as which:
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(0, written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            which.assert_not_called()

    def test_cluster_official_keeps_the_urllib_backend(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(
                root,
                server.url,
                local_path=root / "cluster" / "data.cdf",
                source="official",
                mission="cluster",
            )
            with mock.patch.object(downloads.shutil, "which") as which:
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            which.assert_not_called()

    def test_cdaweb_and_cluster_official_ignore_lasp_cooldown(self) -> None:
        cases = (
            ("cdaweb", "mms", Path("cdaweb/data.cdf")),
            ("official", "cluster", Path("cluster/data.cdf")),
        )
        for source, mission, rel_path in cases:
            with self.subTest(source=source, mission=mission):
                def callback(handler):
                    send_response(handler, 200, CDF_PAYLOAD)

                with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
                    root = Path(temp_dir)
                    options = self.make_options(root)
                    task = self.make_task(
                        root,
                        server.url,
                        local_path=root / rel_path,
                        source=source,
                        mission=mission,
                    )
                    limiter = mock.Mock(spec=LaspRequestLimiter)
                    written = self.run_download(
                        task,
                        options,
                        expected_size=len(CDF_PAYLOAD),
                        lasp_limiter=limiter,
                    )
                self.assertEqual(len(CDF_PAYLOAD), written)
                limiter.acquire.assert_not_called()
                limiter.record_429.assert_not_called()

    def test_spdf_keeps_the_urllib_backend(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url, source="spdf")
            with mock.patch.object(downloads.shutil, "which") as which:
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            which.assert_not_called()

    def test_curl_success_with_invalid_cdf_is_not_committed(self) -> None:
        def fake_run(args, _cancel_event):
            part_path = Path(args[args.index("--output") + 1])
            header_path = Path(args[args.index("--dump-header") + 1])
            part_path.write_bytes(b"bad!")
            header_path.write_text(
                "HTTP/1.1 200 OK\r\nContent-Length: 4\r\n"
                "Content-Type: application/octet-stream\r\n\r\n",
                encoding="iso-8859-1",
            )
            return 0, "CURL_HTTP_CODE:200", "", False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, "https://lasp.example/data.cdf", source="official")
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=fake_run
            ), self.assertRaises(downloads.PermanentDownloadError):
                self.run_download(task, options, expected_size=4)

            self.assertFalse(task.local_path.exists())
            self.assertFalse(task.temp_path.exists())

    @unittest.skipUnless(shutil.which("curl"), "system curl is required for the loopback integration test")
    def test_system_curl_downloads_a_fresh_file_against_loopback_server(self) -> None:
        def callback(handler):
            self.assertIsNone(handler.headers.get("Range"))
            self.assertIsNone(handler.headers.get("If-Range"))
            send_response(handler, 200, CDF_PAYLOAD, extra_headers={"ETag": '"v1"'})

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url, source="official")

            written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            self.assertFalse(task.temp_path.exists())

    @unittest.skipUnless(shutil.which("curl"), "system curl is required for the loopback integration test")
    def test_system_curl_retry_resumes_progress_from_previous_process(self) -> None:
        requests: list[str | None] = []

        def callback(handler):
            range_header = handler.headers.get("Range")
            requests.append(range_header)
            if len(requests) == 1:
                handler.send_response(200)
                handler.send_header("Content-Type", "application/octet-stream")
                handler.send_header("Content-Length", str(len(CDF_PAYLOAD)))
                handler.send_header("ETag", '"v1"')
                handler.end_headers()
                handler.wfile.write(CDF_PAYLOAD[:16])
                handler.wfile.flush()
                handler.close_connection = True
                return
            self.assertEqual("bytes=16-", range_header)
            send_response(
                handler,
                206,
                CDF_PAYLOAD[16:],
                extra_headers={
                    "Content-Range": f"bytes 16-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}",
                    "ETag": '"v1"',
                },
            )

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            task = self.make_task(root, server.url, source="official")
            with mock.patch.object(downloads, "retry_wait", return_value=0):
                written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            self.assertEqual([None, "bytes=16-"], requests)

    @unittest.skipUnless(shutil.which("curl"), "system curl is required for the loopback integration test")
    def test_system_curl_resumes_from_part_against_loopback_server(self) -> None:
        requests: list[tuple[str | None, str | None]] = []

        def callback(handler):
            range_header = handler.headers.get("Range")
            requests.append((range_header, handler.headers.get("If-Range")))
            self.assertEqual("bytes=8-", range_header)
            send_response(
                handler,
                206,
                CDF_PAYLOAD[8:],
                extra_headers={
                    "Content-Range": f"bytes 8-{len(CDF_PAYLOAD) - 1}/{len(CDF_PAYLOAD)}",
                    "ETag": '"v1"',
                },
            )

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url, source="official")
            self.write_resumable_part(task, CDF_PAYLOAD[:8])

            written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
            self.assertFalse(task.temp_path.exists())
            self.assertFalse(downloads._resume_metadata_path(task.temp_path).exists())
            self.assertEqual([("bytes=8-", '"v1"')], requests)
