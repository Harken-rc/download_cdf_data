from __future__ import annotations

import logging
import tempfile
import urllib.error
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import cdaweb_direct_download as dl


def test_options(download_dir: Path, **overrides) -> dl.Options:
    raw = {
        "download_dir": str(download_dir),
        "source_priority": ["cdaweb", "official"],
        "max_concurrent": 5,
        "max_retries": 2,
        "timeout_seconds": 10,
        "confirm_before_download": False,
        "resume": True,
        "overwrite_lower_version": True,
        "progress": False,
        "cache_remote_listing": True,
        "source_failover_threshold": 3,
    }
    raw.update(overrides)
    return dl.validate_options(raw)


def null_logger() -> logging.Logger:
    logger = logging.getLogger("test_downloader")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    return logger


class SilentConsole(dl.Console):
    def print(self, message: str = "", *, file=None) -> None:
        return None


class FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None):
        self.status = status
        self.body = body
        self.offset = 0
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def getcode(self) -> int:
        return self.status

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self.body) - self.offset
        chunk = self.body[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


class DownloaderLogicTests(unittest.TestCase):
    def test_expand_download_request_keeps_product_tree_nested(self) -> None:
        request = {
            "mission": "mms",
            "spacecraft": "mms1",
            "instrument": "fpi",
            "time_range": ("2016-01-01", "2016-02-29"),
            "data_tree": {
                "brst": {
                    "l2": {
                        "des-moms": {},
                    }
                }
            },
        }
        targets = dl.validate_and_expand_request(request)
        self.assertEqual(
            [target.user_path for target in targets],
            [
                "mms/mms1/fpi/brst/l2/des-moms/2016/01",
                "mms/mms1/fpi/brst/l2/des-moms/2016/02",
            ],
        )

    def test_expand_download_request_handles_multiple_spacecraft_and_full_years(self) -> None:
        request = {
            "mission": "cluster",
            "spacecraft": ["c1", "c2"],
            "instrument": "efw",
            "time_range": ("2001-01-01", "2002-12-31"),
            "data_tree": {
                "efield_3dvect_spinreso_l3_inertialframe": {},
            },
        }
        targets = dl.validate_and_expand_request(request)
        self.assertEqual(
            [target.user_path for target in targets],
            [
                "cluster/c1/efw/efield_3dvect_spinreso_l3_inertialframe/2001",
                "cluster/c1/efw/efield_3dvect_spinreso_l3_inertialframe/2002",
                "cluster/c2/efw/efield_3dvect_spinreso_l3_inertialframe/2001",
                "cluster/c2/efw/efield_3dvect_spinreso_l3_inertialframe/2002",
            ],
        )

    def test_rejects_old_year_month_style_in_data_tree(self) -> None:
        request = {
            "mission": "cluster",
            "spacecraft": "c1",
            "instrument": "efw",
            "time_range": ("2001-01-01", "2001-12-31"),
            "data_tree": {
                "efield_3dvect_spinreso_l3_inertialframe": {
                    "2001": {}
                }
            },
        }
        with self.assertRaises(dl.ConfigError):
            dl.validate_and_expand_request(request)

    def test_rejects_bad_download_request_dates(self) -> None:
        with self.assertRaises(dl.ConfigError):
            dl.validate_and_expand_request({
                "mission": "cluster",
                "spacecraft": "c1",
                "instrument": "efw",
                "time_range": ("2001-02-01", "2001-01-01"),
                "data_tree": {"product": {}},
            })

    def test_max_concurrent_is_limited_to_five(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            options = test_options(Path(tmp), max_concurrent=8)
        self.assertEqual(options.max_concurrent, 5)
        self.assertTrue(options.max_concurrent_was_limited)

    def test_directory_ambiguity_is_reported(self) -> None:
        class AmbiguousAdapter(dl.HttpDirectoryAdapter):
            source = "fake"

            def list_dirs(self, url: str) -> list[dl.DirectoryEntry]:
                return [
                    dl.DirectoryEntry("brst_l2", "https://example/brst_l2/", True),
                    dl.DirectoryEntry("srvy_l2", "https://example/srvy_l2/", True),
                ]

        with tempfile.TemporaryDirectory() as tmp:
            adapter = AmbiguousAdapter(test_options(Path(tmp)), dl.ResolveStats(), null_logger())
            with self.assertRaises(dl.AmbiguityError) as caught:
                adapter.match_dir("https://example/", "l2", "mms/mms1/fpi/l2/2016")
        self.assertIn("目标路径存在歧义", str(caught.exception))

    def test_parent_directory_links_are_not_recurred_into(self) -> None:
        class ListingAdapter(dl.HttpDirectoryAdapter):
            source = "fake"

            def fetch_text(self, url: str) -> str:
                return """
                <a href="/pub/data/cluster/c1/efw/product/">Parent Directory</a>
                <a href="file_v1.0.0.cdf">file_v1.0.0.cdf</a> 2026-01-01 1K
                """

        with tempfile.TemporaryDirectory() as tmp:
            adapter = ListingAdapter(test_options(Path(tmp)), dl.ResolveStats(), null_logger())
            entries = adapter.list_entries("https://example/pub/data/cluster/c1/efw/product/2001/")

        self.assertEqual([entry.name for entry in entries], ["file_v1.0.0.cdf"])

    def test_collect_files_filters_by_requested_date_range(self) -> None:
        class DateFilteringAdapter(dl.GenericHttpSourceAdapter):
            source = "fake"

            def mission_root(self, mission: str) -> str:
                return "https://example/"

            def list_entries(self, url: str) -> tuple[dl.DirectoryEntry, ...]:
                return (
                    dl.DirectoryEntry("file_20160101_v1.0.0.cdf", "https://example/file_20160101_v1.0.0.cdf", False, 1),
                    dl.DirectoryEntry("file_20160102_v1.0.0.cdf", "https://example/file_20160102_v1.0.0.cdf", False, 1),
                    dl.DirectoryEntry("file_without_date_v1.0.0.cdf", "https://example/file_without_date_v1.0.0.cdf", False, 1),
                )

        with tempfile.TemporaryDirectory() as tmp:
            adapter = DateFilteringAdapter(test_options(Path(tmp)), dl.ResolveStats(), null_logger())
            target = dl.UserTarget(
                ("mms", "mms1", "fpi", "brst", "l2", "des-moms", "2016", "01"),
                "mms/mms1/fpi/brst/l2/des-moms/2016/01",
                "2016",
                "01",
                date(2016, 1, 2),
                date(2016, 1, 2),
            )
            files = adapter.collect_files_recursive(
                "https://example/",
                "mms",
                ("mms1", "fpi", "brst", "l2", "des-moms", "2016", "01"),
                target,
                "2016",
                "01",
            )

        self.assertEqual(
            [item.file_name for item in files],
            ["file_20160102_v1.0.0.cdf", "file_without_date_v1.0.0.cdf"],
        )

    def test_build_tasks_detects_lower_local_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "mms" / "mms1" / "fpi" / "brst" / "l2" / "des-moms" / "2016" / "01"
            parent.mkdir(parents=True)
            old = parent / "mms1_fpi_brst_l2_des-moms_20160101_v1.0.0.cdf"
            old.write_bytes(b"old")
            new_name = "mms1_fpi_brst_l2_des-moms_20160101_v2.0.0.cdf"
            remote = dl.RemoteFile(
                source="cdaweb",
                mission="mms",
                spacecraft="mms1",
                user_path="mms/mms1/fpi/brst/l2/des-moms/2016/01",
                resolved_remote_dir="https://example/",
                remote_url="https://example/" + new_name,
                local_rel_path=Path("mms/mms1/fpi/brst/l2/des-moms/2016/01") / new_name,
                file_name=new_name,
                year="2016",
                month="01",
                version_text="2.0.0",
                version=(2, 0, 0),
                size=7,
                logical_key=(
                    "mms", "mms1", "fpi", "brst", "l2", "des-moms", "2016", "01",
                    "mms1_fpi_brst_l2_des-moms_20160101",
                ),
            )

            tasks, summary = dl.build_tasks([remote], test_options(root))

        self.assertEqual(summary.need_download, 1)
        self.assertEqual(summary.need_update, 1)
        self.assertEqual(tasks[0].action, "download")
        self.assertEqual(len(tasks[0].replace_candidates), 1)

    def test_resolve_uses_official_when_cdaweb_fails(self) -> None:
        class FailingAdapter:
            def resolve_target(self, target):
                raise dl.SourceUnavailable("cdaweb timeout")

        class OfficialAdapter:
            def resolve_target(self, target):
                return [
                    dl.RemoteFile(
                        source="official",
                        mission="mms",
                        spacecraft="mms1",
                        user_path=target.user_path,
                        resolved_remote_dir="https://official/",
                        remote_url="https://official/file_v1.0.0.cdf",
                        local_rel_path=Path("mms/mms1/file_v1.0.0.cdf"),
                        file_name="file_v1.0.0.cdf",
                        year="2016",
                        month=None,
                        version_text="1.0.0",
                        version=(1, 0, 0),
                        size=2,
                        logical_key=("mms", "mms1", "file"),
                    )
                ]

        def fake_adapter(source, mission, options, stats, logger):
            return FailingAdapter() if source == "cdaweb" else OfficialAdapter()

        with tempfile.TemporaryDirectory() as tmp:
            target = dl.UserTarget(("mms", "mms1", "file", "2016"), "mms/mms1/file/2016", "2016", None)
            with mock.patch("cdaweb_direct_download.adapter_for", side_effect=fake_adapter):
                files, _stats = dl.resolve_targets([target], test_options(Path(tmp)), null_logger())

        self.assertEqual(files[0].source, "official")

    def test_resolve_skips_date_targets_outside_remote_range(self) -> None:
        class DateAwareAdapter:
            def resolve_target(self, target):
                if target.year == "2002":
                    raise dl.DateTargetUnavailable("no 2002 directory")
                return [
                    dl.RemoteFile(
                        source="cdaweb",
                        mission="cluster",
                        spacecraft="c1",
                        user_path=target.user_path,
                        resolved_remote_dir="https://cdaweb/",
                        remote_url="https://cdaweb/file_20010101_v1.0.0.cdf",
                        local_rel_path=Path("cluster/c1/file_20010101_v1.0.0.cdf"),
                        file_name="file_20010101_v1.0.0.cdf",
                        year="2001",
                        month=None,
                        version_text="1.0.0",
                        version=(1, 0, 0),
                        size=2,
                        logical_key=("cluster", "c1", "file_20010101"),
                    )
                ]

        def fake_adapter(source, mission, options, stats, logger):
            return DateAwareAdapter()

        with tempfile.TemporaryDirectory() as tmp:
            targets = [
                dl.UserTarget(("cluster", "c1", "efw", "product", "2001"), "cluster/c1/efw/product/2001", "2001", None),
                dl.UserTarget(("cluster", "c1", "efw", "product", "2002"), "cluster/c1/efw/product/2002", "2002", None),
            ]
            with mock.patch("cdaweb_direct_download.adapter_for", side_effect=fake_adapter):
                files, stats = dl.resolve_targets(
                    targets,
                    test_options(Path(tmp), source_priority=["cdaweb"]),
                    null_logger(),
                )

        self.assertEqual([item.year for item in files], ["2001"])
        self.assertEqual(stats.skipped_date_targets, 1)

    def test_resolve_still_errors_on_bad_product_path(self) -> None:
        class BadProductAdapter:
            def resolve_target(self, target):
                raise dl.ResolveError("product not found")

        def fake_adapter(source, mission, options, stats, logger):
            return BadProductAdapter()

        with tempfile.TemporaryDirectory() as tmp:
            target = dl.UserTarget(("cluster", "c1", "efw", "bad_product", "2001"), "cluster/c1/efw/bad_product/2001", "2001", None)
            with mock.patch("cdaweb_direct_download.adapter_for", side_effect=fake_adapter):
                with self.assertRaises(dl.ResolveError):
                    dl.resolve_targets(
                        [target],
                        test_options(Path(tmp), source_priority=["cdaweb"]),
                        null_logger(),
                    )

    def test_execute_task_switches_to_official_after_cdaweb_download_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / "mms" / "file_v1.0.0.cdf"
            task = dl.DownloadTask(
                source="cdaweb",
                mission="mms",
                spacecraft="mms1",
                user_path="mms/mms1/file/2016",
                resolved_remote_dir="https://cdaweb/",
                remote_url="https://cdaweb/file_v1.0.0.cdf",
                local_path=local,
                temp_path=local.with_name(local.name + ".part"),
                file_name=local.name,
                year="2016",
                month=None,
                version_text="1.0.0",
                version=(1, 0, 0),
                size=2,
                alternate_urls=(dl.AlternateUrl("official", "https://official/file_v1.0.0.cdf", 2),),
                logical_key=("mms", "file"),
                action="download",
            )

            def fake_urlopen(request, timeout):
                if "cdaweb" in request.full_url:
                    raise urllib.error.URLError("network down")
                return FakeResponse(200, b"ok", {"Content-Type": "application/octet-stream"})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                result = dl.execute_task(
                    task,
                    test_options(root, max_retries=1),
                    dl.SourceHealth(3),
                    dl.ProgressState(),
                    SilentConsole(),
                    null_logger(),
                )

            self.assertEqual(result.status, "downloaded")
            self.assertEqual(result.source, "official")
            self.assertEqual(result.switched_source, 1)
            self.assertEqual(local.read_bytes(), b"ok")

    def test_later_tasks_skip_cdaweb_after_global_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = []
            for index in (1, 2):
                local = root / "mms" / f"file{index}_v1.0.0.cdf"
                tasks.append(
                    dl.DownloadTask(
                        source="cdaweb",
                        mission="mms",
                        spacecraft="mms1",
                        user_path=f"mms/mms1/file{index}/2016",
                        resolved_remote_dir="https://cdaweb/",
                        remote_url=f"https://cdaweb/file{index}_v1.0.0.cdf",
                        local_path=local,
                        temp_path=local.with_name(local.name + ".part"),
                        file_name=local.name,
                        year="2016",
                        month=None,
                        version_text="1.0.0",
                        version=(1, 0, 0),
                        size=2,
                        alternate_urls=(dl.AlternateUrl("official", f"https://official/file{index}_v1.0.0.cdf", 2),),
                        logical_key=("mms", f"file{index}"),
                        action="download",
                    )
                )

            calls = {"cdaweb": 0, "official": 0}

            def fake_urlopen(request, timeout):
                if "cdaweb" in request.full_url:
                    calls["cdaweb"] += 1
                    raise urllib.error.URLError("network down")
                calls["official"] += 1
                return FakeResponse(200, b"ok", {"Content-Type": "application/octet-stream"})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                code = dl.run_downloads(
                    tasks,
                    test_options(root, max_concurrent=1, max_retries=1, source_failover_threshold=1),
                    root / "run.log",
                    SilentConsole(),
                    null_logger(),
                )

            self.assertEqual(code, 0)
            self.assertEqual(calls, {"cdaweb": 1, "official": 2})
            self.assertEqual((root / "mms" / "file1_v1.0.0.cdf").read_bytes(), b"ok")
            self.assertEqual((root / "mms" / "file2_v1.0.0.cdf").read_bytes(), b"ok")

    def test_alternate_url_can_use_own_local_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdaweb_local = root / "cluster" / "c1" / "file_v1.0.0.cef"
            official_rel = Path("cluster/c1/file_v1.0.0.tgz")
            task = dl.DownloadTask(
                source="cdaweb",
                mission="cluster",
                spacecraft="c1",
                user_path="cluster/c1/efw/product/2001",
                resolved_remote_dir="https://cdaweb/",
                remote_url="https://cdaweb/file_v1.0.0.cef",
                local_path=cdaweb_local,
                temp_path=cdaweb_local.with_name(cdaweb_local.name + ".part"),
                file_name=cdaweb_local.name,
                year="2001",
                month=None,
                version_text="1.0.0",
                version=(1, 0, 0),
                size=None,
                alternate_urls=(dl.AlternateUrl("official", "https://official/file_v1.0.0.tgz", None, official_rel, official_rel.name),),
                logical_key=("cluster", "c1", "file"),
                action="download",
            )

            def fake_urlopen(request, timeout):
                if "cdaweb" in request.full_url:
                    raise urllib.error.URLError("network down")
                return FakeResponse(200, b"tgz", {"Content-Type": "application/x-gzip"})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                result = dl.execute_task(
                    task,
                    test_options(root, max_retries=1, source_failover_threshold=1),
                    dl.SourceHealth(1),
                    dl.ProgressState(),
                    SilentConsole(),
                    null_logger(),
                )

            self.assertEqual(result.status, "downloaded")
            self.assertEqual(result.file_name, "file_v1.0.0.tgz")
            self.assertFalse(cdaweb_local.exists())
            self.assertEqual((root / official_rel).read_bytes(), b"tgz")

    def test_download_from_url_resumes_part_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / "mms" / "file_v1.0.0.cdf"
            part = local.with_name(local.name + ".part")
            part.parent.mkdir(parents=True)
            part.write_bytes(b"ab")
            task = dl.DownloadTask(
                source="cdaweb",
                mission="mms",
                spacecraft="mms1",
                user_path="mms/mms1/file/2016",
                resolved_remote_dir="https://example/",
                remote_url="https://example/file_v1.0.0.cdf",
                local_path=local,
                temp_path=part,
                file_name=local.name,
                year="2016",
                month=None,
                version_text="1.0.0",
                version=(1, 0, 0),
                size=4,
                alternate_urls=(),
                logical_key=("mms", "file"),
                action="download",
            )
            requests = []

            def fake_urlopen(request, timeout):
                requests.append(request)
                return FakeResponse(206, b"cd", {"Content-Type": "application/octet-stream"})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                written = dl.download_from_url(
                    task,
                    task.remote_url,
                    4,
                    "cdaweb",
                    test_options(root),
                    SilentConsole(),
                    null_logger(),
                )

            self.assertEqual(written, 4)
            self.assertEqual(local.read_bytes(), b"abcd")
            self.assertEqual(requests[0].get_header("Range"), "bytes=2-")
            self.assertFalse(part.exists())


if __name__ == "__main__":
    unittest.main()
