from __future__ import annotations

import inspect
import logging
import tempfile
import time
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
            "user_path": "mms/mms1/fpi/brst/l2/2024/01",
            "remote_url": url,
            "local_path": local_path,
            "temp_path": local_path.with_name(local_path.name + ".part"),
            "file_name": local_path.name,
            "year": "2024",
            "month": "01",
            "version": (1, 0, 0),
            "size": None,
            "logical_key": ("mms", "mms1", "data"),
            "action": "download",
        }
        parameters = inspect.signature(DownloadTask).parameters
        return DownloadTask(**{key: value for key, value in values.items() if key in parameters})

    def run_download(self, task, options, *, expected_size=None, attempts=None):
        return download_from_url(
            task,
            task.remote_url,
            expected_size,
            task.source,
            options,
            mock.Mock(),
            mock.Mock(spec=logging.Logger),
            attempt_limit=attempts,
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
                user_path="mms/mms1/fpi/brst/l2/2024/01",
                remote_url="https://example.invalid/data.cdf",
                local_rel_path=rel_path,
                file_name="data.cdf",
                year="2024",
                month="01",
                version=None,
                size=None,
                approx_size=None,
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
            user_path="mms/mms1/fpi/brst/l2/2024/01",
            remote_url="https://example.invalid/data_v1.0.0.cdf",
            local_rel_path=remote_rel,
            file_name=remote_rel.name,
            year="2024",
            month="01",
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
            written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())

    def test_cdaweb_and_cluster_official_download_successfully(self) -> None:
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
                    written = self.run_download(
                        task,
                        options,
                        expected_size=len(CDF_PAYLOAD),
                    )
                self.assertEqual(len(CDF_PAYLOAD), written)

    def test_spdf_keeps_the_urllib_backend(self) -> None:
        def callback(handler):
            send_response(handler, 200, CDF_PAYLOAD)

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            root = Path(temp_dir)
            options = self.make_options(root)
            task = self.make_task(root, server.url, source="spdf")
            written = self.run_download(task, options, expected_size=len(CDF_PAYLOAD))

            self.assertEqual(len(CDF_PAYLOAD), written)
            self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
