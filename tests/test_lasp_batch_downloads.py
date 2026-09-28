from __future__ import annotations

import inspect
import logging
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import downloads
from core import DEFAULT_TREE_OPTIONS, DownloadResult, DownloadTask, validate_options
from downloads import (
    BatchValidationError,
    DownloadSourceUnavailable,
    TransientDownloadError,
    execute_downloads,
    plan_lasp_batches,
)
from lasp_limiter import LaspCooldown, LaspRequestLimiter
from tests.support import OfflineTestCase


CDF_PAYLOAD = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)
MIB = 1024 * 1024


class LaspBatchTests(OfflineTestCase):
    def make_options(
        self,
        root: Path,
        *,
        retries: int = 1,
        target: int = 300,
        maximum: int = 500,
        max_files: int = 12,
        enabled: bool = True,
    ):
        raw = dict(DEFAULT_TREE_OPTIONS)
        raw.update(
            {
                "download_dir": str(root),
                "source_priority": ["official", "cdaweb", "spdf"],
                "max_concurrent": 2,
                "max_retries": retries,
                "timeout_seconds": 2,
                "confirm_before_download": False,
                "progress": False,
                "lasp_min_request_interval_seconds": 0,
                "lasp_batch_enabled": enabled,
                "lasp_batch_target_mib": target,
                "lasp_batch_max_mib": maximum,
                "lasp_batch_max_files": max_files,
            }
        )
        return validate_options(raw)

    def make_task(
        self,
        root: Path,
        name: str,
        size: int | None,
        *,
        action: str = "download",
        source: str = "official",
        mission: str = "mms",
    ) -> DownloadTask:
        local_path = root / "mms" / "mms1" / "edp" / "brst" / "l2" / "dce" / "2020" / "08" / "01" / name
        return DownloadTask(
            source=source,
            mission=mission,
            spacecraft="mms1",
            user_path="mms/mms1/edp/brst/l2/dce",
            resolved_remote_dir="https://lasp.colorado.edu/mms/data/",
            remote_url=f"https://lasp.colorado.edu/mms/sdc/public/data/mms1/edp/brst/l2/dce/2020/08/01/{name}",
            local_path=local_path,
            temp_path=local_path.with_name(local_path.name + ".part"),
            file_name=name,
            year="2020",
            month="08",
            version_text="1.0.0",
            version=(1, 0, 0),
            size=size,
            logical_key=(*local_path.parent.relative_to(root).parts, name),
            action=action,
        )

    @staticmethod
    def archive_path(root: Path, name: str) -> str:
        return f"mms/data/mms1/edp/brst/l2/dce/2020/08/01/{name}"

    def write_zip(self, path: Path, entries: list[tuple[str, bytes]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, payload in entries:
                archive.writestr(name, payload)

    def fake_successful_curl(self, entries: list[tuple[str, bytes]], captured: list[list[str]] | None = None):
        def run(args, _cancel_event):
            if captured is not None:
                captured.append(args)
            output = Path(args[args.index("--output") + 1])
            headers = Path(args[args.index("--dump-header") + 1])
            self.write_zip(output, entries)
            headers.write_text("HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\n\r\n", encoding="ascii")
            return 0, "\nCURL_HTTP_CODE:200\n", "", False

        return run

    def test_planner_groups_around_target_and_enforces_all_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = [self.make_task(root, f"file_{index}.cdf", 40 * MIB) for index in range(20)]
            plan = plan_lasp_batches(tasks, options)
            self.assertEqual([8, 8, 4], [len(batch) for batch in plan.batches])
            self.assertTrue(all(sum(task.size or 0 for task in batch) <= 500 * MIB for batch in plan.batches))
            self.assertTrue(all(len(batch) <= 12 for batch in plan.batches))

            special = [
                self.make_task(root, "unknown.cdf", None),
                self.make_task(root, "too_large.cdf", 501 * MIB),
                self.make_task(root, "only_batch_member.cdf", 40 * MIB),
                self.make_task(root, "skipped.cdf", 40 * MIB, action="skip"),
            ]
            fallback = plan_lasp_batches(special, options)
            self.assertFalse(fallback.batches)
            self.assertEqual(tuple(special), fallback.individual)

    def test_planner_rejects_duplicate_names_and_non_lasp_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            duplicate_a = self.make_task(root, "same.cdf", 40 * MIB)
            duplicate_b = self.make_task(root, "same.cdf", 40 * MIB)
            cdaweb = self.make_task(root, "cdaweb.cdf", 40 * MIB, source="cdaweb")
            cluster = self.make_task(root, "cluster.cdf", 40 * MIB, mission="cluster")
            non_cdf = self.make_task(root, "metadata.json", 40 * MIB)
            plan = plan_lasp_batches([duplicate_a, duplicate_b, cdaweb, cluster, non_cdf], options)
            self.assertFalse(plan.batches)
            self.assertEqual(5, len(plan.individual))

            disabled = plan_lasp_batches(
                [self.make_task(root, "a.cdf", 40 * MIB), self.make_task(root, "b.cdf", 40 * MIB)],
                self.make_options(root, enabled=False),
            )
            self.assertFalse(disabled.batches)
            self.assertEqual(2, len(disabled.individual))

    def test_real_lasp_paths_stage_by_task_local_path_without_extractall(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = tuple(
                self.make_task(root, name, len(CDF_PAYLOAD))
                for name in ("first.cdf", "second.cdf")
            )
            zip_path = root / ".batch_tmp" / "test.zip.part"
            self.write_zip(
                zip_path,
                [(self.archive_path(root, task.file_name), CDF_PAYLOAD) for task in tasks],
            )
            files_dir = root / ".batch_tmp" / "files"
            staged = downloads._validate_and_stage_batch(
                zip_path, {"content-type": "application/zip"}, tasks, options, files_dir
            )
            self.assertEqual(set(task.file_name for task in tasks), set(staged))
            self.assertFalse((root / "mms" / "data").exists())
            self.assertNotIn("extractall", inspect.getsource(downloads._validate_and_stage_batch))

    def test_zip_validation_rejects_set_duplicates_unsafe_paths_and_error_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            cases = {
                "missing": [("a.cdf", CDF_PAYLOAD)],
                "unexpected": [("a.cdf", CDF_PAYLOAD), ("other.cdf", CDF_PAYLOAD)],
                "duplicate basename": [("one/a.cdf", CDF_PAYLOAD), ("two/a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)],
                "unsafe file": [("../a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)],
                "unsafe directory": [("../escape/", b""), ("a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)],
            }
            for label, entries in cases.items():
                with self.subTest(label=label):
                    zip_path = root / f"{label.replace(' ', '_')}.zip"
                    self.write_zip(zip_path, entries)
                    with self.assertRaises(BatchValidationError):
                        downloads._validate_and_stage_batch(
                            zip_path, {"content-type": "application/zip"}, tasks, options, root / f"files_{label}"
                        )

            duplicate_path = root / "duplicate.zip"
            with zipfile.ZipFile(duplicate_path, "w") as archive:
                with self.assertWarns(UserWarning):
                    archive.writestr("a.cdf", CDF_PAYLOAD)
                    archive.writestr("a.cdf", CDF_PAYLOAD)
                archive.writestr("b.cdf", CDF_PAYLOAD)
            with self.assertRaisesRegex(BatchValidationError, "重复 ZIP entry"):
                downloads._validate_and_stage_batch(
                    duplicate_path, {"content-type": "application/zip"}, tasks, options, root / "duplicate_files"
                )

            non_zip = root / "error.bin"
            non_zip.write_bytes(b"<html>error</html>")
            for content_type in ("text/html", "application/json"):
                with self.assertRaises(BatchValidationError):
                    downloads._validate_and_stage_batch(
                        non_zip, {"content-type": content_type}, tasks, options, root / "error_files"
                    )
            with self.assertRaisesRegex(BatchValidationError, "is_zipfile"):
                downloads._validate_and_stage_batch(
                    non_zip, {"content-type": "application/zip"}, tasks, options, root / "invalid_zip"
                )

            wrong_path = root / "wrong-path.zip"
            self.write_zip(
                wrong_path,
                [("mms/data/wrong/location/a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)],
            )
            with self.assertRaisesRegex(BatchValidationError, "local_path"):
                downloads._validate_and_stage_batch(
                    wrong_path, {"content-type": "application/zip"}, tasks, options, root / "wrong_path_files"
                )

    def test_crc_member_sizes_and_cdf_structure_are_required(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            zip_path = root / "members.zip"
            self.write_zip(zip_path, [("a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)])
            with mock.patch.object(zipfile.ZipFile, "testzip", return_value="a.cdf"):
                with self.assertRaisesRegex(BatchValidationError, "CRC"):
                    downloads._validate_and_stage_batch(
                        zip_path, {"content-type": "application/zip"}, tasks, options, root / "crc"
                    )

            wrong_size_tasks = (self.make_task(root, "a.cdf", len(CDF_PAYLOAD) + 1), tasks[1])
            with self.assertRaisesRegex(BatchValidationError, "member 大小"):
                downloads._validate_and_stage_batch(
                    zip_path, {"content-type": "application/zip"}, wrong_size_tasks, options, root / "size"
                )

            invalid_path = root / "invalid-cdf.zip"
            invalid = b"not-a-cdf" + (b"x" * (len(CDF_PAYLOAD) - 9))
            self.write_zip(invalid_path, [("a.cdf", invalid), ("b.cdf", CDF_PAYLOAD)])
            with self.assertRaisesRegex(BatchValidationError, "CDF 结构"):
                downloads._validate_and_stage_batch(
                    invalid_path, {"content-type": "application/zip"}, tasks, options, root / "invalid"
                )

            with mock.patch.object(downloads.shutil, "copyfileobj", side_effect=lambda src, dst, length: dst.write(src.read(8))):
                with self.assertRaisesRegex(BatchValidationError, "staging 大小"):
                    downloads._validate_and_stage_batch(
                        zip_path, {"content-type": "application/zip"}, tasks, options, root / "short"
                    )

    def test_invalid_second_member_commits_nothing_and_preserves_individual_partials(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            for task in tasks:
                task.temp_path.parent.mkdir(parents=True, exist_ok=True)
                task.temp_path.write_bytes(b"old partial")
                downloads._write_resume_metadata(task.temp_path, task.remote_url, "ETag", '"old"')
            invalid = b"not-a-cdf" + (b"x" * (len(CDF_PAYLOAD) - 9))
            entries = [("a.cdf", CDF_PAYLOAD), ("b.cdf", invalid)]
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=self.fake_successful_curl(entries)
            ):
                with self.assertRaises(BatchValidationError):
                    downloads._download_lasp_batch(
                        tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), threading.Event(),
                        LaspRequestLimiter(0), 1, 1
                    )
            for task in tasks:
                self.assertFalse(task.local_path.exists())
                self.assertEqual(b"old partial", task.temp_path.read_bytes())
                self.assertTrue(downloads._resume_metadata_path(task.temp_path).exists())

    def test_success_commits_all_and_only_then_removes_old_individual_partials(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            for task in tasks:
                task.temp_path.parent.mkdir(parents=True, exist_ok=True)
                task.temp_path.write_bytes(b"old partial")
                downloads._write_resume_metadata(task.temp_path, task.remote_url, "ETag", '"old"')
            entries = [("a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)]
            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=self.fake_successful_curl(entries)
            ):
                outcome = downloads._download_lasp_batch(
                    tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), threading.Event(),
                    LaspRequestLimiter(0), 1, 1
                )
            self.assertEqual(2, len(outcome.results))
            for task in tasks:
                self.assertEqual(CDF_PAYLOAD, task.local_path.read_bytes())
                self.assertFalse(task.temp_path.exists())
                self.assertFalse(downloads._resume_metadata_path(task.temp_path).exists())

    def test_batch_curl_never_resumes_and_retry_starts_from_zero(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            captured: list[list[str]] = []
            output_existed_at_start: list[bool] = []

            def run(args, _cancel_event):
                captured.append(args)
                output = Path(args[args.index("--output") + 1])
                headers = Path(args[args.index("--dump-header") + 1])
                output_existed_at_start.append(output.exists())
                if len(captured) == 1:
                    output.write_bytes(b"failed partial")
                    return 28, "", "timeout", False
                self.write_zip(output, [("a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)])
                headers.write_text("HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\n\r\n", encoding="ascii")
                return 0, "\nCURL_HTTP_CODE:200\n", "", False

            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=run
            ), mock.patch.object(downloads, "retry_wait", return_value=0):
                downloads._download_lasp_batch(
                    tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), threading.Event(),
                    LaspRequestLimiter(0), 1, 1
                )
            self.assertEqual([False, False], output_existed_at_start)
            for args in captured:
                self.assertIn("--disable", args)
                self.assertIn("--location", args)
                self.assertIn("--fail", args)
                self.assertEqual("0", args[args.index("--retry") + 1])
                forbidden = {"--continue-at", "-C", "--range", "Range", "If-Range"}
                self.assertTrue(forbidden.isdisjoint(args))

    def test_batch_429_records_cooldown_before_release_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, retries=2)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            events: list[str] = []

            class TrackingLimiter:
                def acquire(self, _cancel):
                    events.append("acquire")

                def record_429(self, value):
                    events.append(f"record_429:{value}")
                    return LaspCooldown(0, value, True, SimpleNamespace(isoformat=lambda: "now"), 1)

                def release(self):
                    events.append("release")

                def record_success(self):
                    events.append("success")

            attempts = 0

            def run(args, _cancel_event):
                nonlocal attempts
                attempts += 1
                headers = Path(args[args.index("--dump-header") + 1])
                if attempts == 1:
                    headers.write_text("HTTP/1.1 429 Too Many Requests\r\nRetry-After: 7\r\n\r\n", encoding="ascii")
                    return 22, "\nCURL_HTTP_CODE:429\n", "", False
                output = Path(args[args.index("--output") + 1])
                self.write_zip(output, [("a.cdf", CDF_PAYLOAD), ("b.cdf", CDF_PAYLOAD)])
                headers.write_text("HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\n\r\n", encoding="ascii")
                return 0, "\nCURL_HTTP_CODE:200\n", "", False

            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=run
            ):
                downloads._download_lasp_batch(
                    tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), threading.Event(),
                    TrackingLimiter(), 1, 1
                )
            self.assertEqual(["acquire", "record_429:7", "release", "acquire", "release", "success"], events)

    def test_interrupted_batch_removes_zip_partial_but_preserves_individual_partial(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root)
            tasks = tuple(self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf"))
            tasks[0].temp_path.parent.mkdir(parents=True, exist_ok=True)
            tasks[0].temp_path.write_bytes(b"old individual partial")

            def interrupted(args, _cancel_event):
                Path(args[args.index("--output") + 1]).write_bytes(b"batch partial")
                return -15, "", "", True

            with mock.patch.object(downloads.shutil, "which", return_value="/usr/bin/curl"), mock.patch.object(
                downloads, "_run_curl_process", side_effect=interrupted
            ):
                with self.assertRaises(KeyboardInterrupt):
                    downloads._download_lasp_batch(
                        tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), threading.Event(),
                        LaspRequestLimiter(0), 1, 1
                    )
            self.assertFalse(downloads._batch_workspace(options, tasks).exists())
            self.assertEqual(b"old individual partial", tasks[0].temp_path.read_bytes())

    def test_exhausted_batch_falls_back_to_existing_individual_backend(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = self.make_options(root, target=1)
            tasks = [self.make_task(root, name, len(CDF_PAYLOAD)) for name in ("a.cdf", "b.cdf")]
            executed: list[str] = []

            def individual(task, *_args, **_kwargs):
                executed.append(task.file_name)
                return DownloadResult("downloaded", task.file_name, task.user_path, task.source, task.size or 0)

            with mock.patch.object(downloads, "_download_lasp_batch", side_effect=BatchValidationError("bad zip")), mock.patch.object(
                downloads, "execute_task", side_effect=individual
            ):
                summary = execute_downloads(
                    tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), lasp_limiter=LaspRequestLimiter(0)
                )
            self.assertEqual(2, summary.downloaded)
            self.assertEqual({"a.cdf", "b.cdf"}, set(executed))

            with mock.patch.object(downloads, "_download_lasp_batch", side_effect=BatchValidationError("bad zip")), mock.patch.object(
                downloads, "execute_task", side_effect=TransientDownloadError("individual failed")
            ):
                with self.assertRaises(DownloadSourceUnavailable):
                    execute_downloads(
                        tasks, options, mock.Mock(), mock.Mock(spec=logging.Logger), lasp_limiter=LaspRequestLimiter(0)
                    )


if __name__ == "__main__":
    unittest.main()
