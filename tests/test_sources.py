from __future__ import annotations

import logging
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sources
import downloads
from core import (
    ConfigError,
    DEFAULT_TREE_OPTIONS,
    DirectoryEntry,
    ResolveStats,
    SourceGroupUnavailable,
    UserTarget,
    validate_options,
)
from downloads import build_tasks
from sources import (
    DateTargetUnavailable,
    HttpDirectoryAdapter,
    ResolveError,
    ResolverSession,
    SourceUnavailable,
    resolve_targets,
)

from tests.support import LocalHTTPServer, OfflineTestCase, send_response


def _make_options(download_dir: Path, *, cache: bool = True):
    raw = dict(DEFAULT_TREE_OPTIONS)
    raw.update(
        {
            "download_dir": str(download_dir),
            "source_priority": ["spdf", "cdaweb"],
            "max_concurrent": 1,
            "max_retries": 1,
            "timeout_seconds": 1,
            "confirm_before_download": False,
            "resume": True,
            "overwrite_lower_version": True,
            "progress": False,
            "cache_remote_listing": cache,
        }
    )
    return validate_options(raw)


class _Adapter:
    def __init__(self, result=None, error: Exception | None = None):
        self.result = [] if result is None else result
        self.error = error
        self.calls = 0

    def resolve_target(self, _target):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result


class SourceFallbackTests(OfflineTestCase):
    def make_options(self, download_dir: Path):
        return _make_options(download_dir)

    def make_target(self, spacecraft: str = "mms1"):
        return UserTarget(
            parts=("mms", spacecraft, "mec", "srvy", "l2", "epht89q", "2024", "01"),
            user_path=f"mms/{spacecraft}/mec/srvy/l2/epht89q/2024/01",
            year="2024",
            month="01",
        )

    def make_remote(self):
        return SimpleNamespace(version=None, local_rel_path=Path("mms/mms1/data.cdf"))

    def resolve_with(self, adapters: dict[str, _Adapter], options, source: str, *, targets=None, console=None):
        requested_sources: list[str] = []

        def factory(source, *_args, **_kwargs):
            requested_sources.append(source)
            return adapters[source]

        with mock.patch.object(sources, "adapter_for", side_effect=factory):
            result = resolve_targets(
                targets or [self.make_target()],
                options,
                mock.Mock(spec=logging.Logger),
                source=source,
                console=console,
            )
        return result, requested_sources

    def test_one_selected_source_is_used_for_the_whole_group(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            remote = self.make_remote()
            cdaweb = _Adapter([remote])
            spdf = _Adapter([self.make_remote()])

            (resolved, _stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "spdf": spdf},
                self.make_options(Path(temp_dir)),
                "cdaweb",
            )

            self.assertEqual([remote], resolved)
            self.assertEqual(["cdaweb"], requested)
            self.assertEqual(0, spdf.calls)

    def test_progress_false_suppresses_per_target_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            console = mock.Mock()
            self.resolve_with(
                {"cdaweb": _Adapter([self.make_remote()]), "spdf": _Adapter([])},
                self.make_options(Path(temp_dir)),
                "cdaweb",
                console=console,
            )
            console.print.assert_not_called()

    def test_one_spacecraft_timeout_aborts_the_whole_selected_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            remote = self.make_remote()
            adapter = _Adapter()

            def resolve(target):
                adapter.calls += 1
                if target.parts[1] == "mms3":
                    raise SourceUnavailable("timeout")
                return [remote]

            adapter.resolve_target = resolve
            with self.assertRaises(SourceGroupUnavailable) as caught:
                self.resolve_with(
                    {"spdf": adapter},
                    self.make_options(Path(temp_dir)),
                    "spdf",
                    targets=[self.make_target("mms2"), self.make_target("mms3"), self.make_target("mms4")],
                )
            self.assertIn("mms3", str(caught.exception))
            self.assertEqual(2, adapter.calls)

    def test_date_target_unavailable_does_not_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cdaweb = _Adapter(error=DateTargetUnavailable("no files in requested month"))
            spdf = _Adapter([self.make_remote()])

            (resolved, _stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "spdf": spdf},
                self.make_options(Path(temp_dir)),
                "cdaweb",
            )

            self.assertEqual([], resolved)
            self.assertEqual(["cdaweb"], requested)
            self.assertEqual(0, spdf.calls)

    def test_path_resolution_error_does_not_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cdaweb = _Adapter(error=ResolveError("ambiguous configured product path"))
            spdf = _Adapter([self.make_remote()])

            with self.assertRaises(ResolveError):
                self.resolve_with(
                    {"cdaweb": cdaweb, "spdf": spdf},
                    self.make_options(Path(temp_dir)),
                    "cdaweb",
                )

            self.assertEqual(0, spdf.calls)

    def test_spdf_uses_the_permanent_archive_host(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = sources.SpdfSourceAdapter(
                self.make_options(Path(temp_dir)), ResolveStats(), mock.Mock(spec=logging.Logger)
            )
            self.assertEqual("https://spdf.gsfc.nasa.gov/pub/data", adapter.root_url)

    def test_directory_matching_does_not_accept_a_unique_substring(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            options = self.make_options(Path(temp_dir))
            adapter = sources.CdawebSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            with mock.patch.object(
                adapter,
                "list_dirs",
                return_value=[DirectoryEntry("mec2", "https://example.invalid/mec2/", True)],
            ):
                with self.assertRaises(ResolveError):
                    adapter.match_dir("https://example.invalid/", "mec", "mms/mms1/mec")

    def test_year_lookup_source_failure_is_not_reclassified_as_no_data(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            options = self.make_options(Path(temp_dir))
            adapter = sources.CdawebSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            prefix_entries = [
                DirectoryEntry(name, f"https://example.invalid/{index}/", True)
                for index, name in enumerate(("mms1", "mec", "srvy", "l2", "epht89q"), 1)
            ]
            with mock.patch.object(
                adapter,
                "match_entry",
                side_effect=[*prefix_entries, SourceUnavailable("timeout")],
            ):
                with self.assertRaises(SourceUnavailable):
                    adapter.resolve_target(self.make_target())

    def test_year_lookup_read_error_is_not_reclassified_as_no_data(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            options = self.make_options(Path(temp_dir))
            adapter = sources.CdawebSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            prefix_entries = [
                DirectoryEntry(name, f"https://example.invalid/{index}/", True)
                for index, name in enumerate(("mms1", "mec", "srvy", "l2", "epht89q"), 1)
            ]
            with mock.patch.object(
                adapter,
                "match_entry",
                side_effect=[*prefix_entries, ResolveError("stale directory returned HTTP 404")],
            ):
                try:
                    adapter.resolve_target(self.make_target())
                except ResolveError as exc:
                    self.assertNotIsInstance(exc, DateTargetUnavailable)
                else:
                    self.fail("year lookup read error should propagate")


class MmsUnifiedLayoutTests(OfflineTestCase):
    @staticmethod
    def make_target(product_parts: tuple[str, ...], day: date) -> UserTarget:
        parts = ("mms", *product_parts)
        return UserTarget(parts, "/".join(parts), None, None, day, day)

    @staticmethod
    def archive_file(
        root: Path,
        target: UserTarget,
        rel_parts: tuple[str, ...],
        file_name: str,
        adapter_class=sources.CdawebSourceAdapter,
    ):
        adapter = adapter_class(
            _make_options(root), ResolveStats(), mock.Mock(spec=logging.Logger)
        )
        entry = DirectoryEntry(file_name, f"https://example.invalid/{file_name}", False, 10)
        interval = sources._file_interval(file_name, rel_parts)
        return adapter._remote_file(entry, rel_parts, target, explicit=False, interval=interval)

    def test_brst_cdaweb_path_and_logical_key(self) -> None:
        file_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.2.cdf"
        product = ("mms4", "edp", "brst", "l2", "dce")
        target = self.make_target(product, date(2019, 1, 31))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cdaweb = self.archive_file(root, target, ("mms", *product, "2019", "01"), file_name)
            spdf = self.archive_file(
                root, target, ("mms", *product, "2019", "01", "31"), file_name,
                adapter_class=sources.SpdfSourceAdapter,
            )

        expected = Path("mms", *product, "2019", "01", file_name)
        expected_key = (*expected.parts[:-1], "mms4_edp_brst_l2_dce_20190131235953")
        self.assertEqual(expected, cdaweb.local_rel_path)
        self.assertEqual(expected_key, cdaweb.logical_key)
        self.assertEqual(cdaweb.local_rel_path, spdf.local_rel_path)
        self.assertEqual(cdaweb.logical_key, spdf.logical_key)

    def test_srvy_cdaweb_eight_digit_date_path_and_logical_key(self) -> None:
        file_name = "mms4_fgm_srvy_l2_20190131_v5.0.0.cdf"
        product = ("mms4", "fgm", "srvy", "l2")
        target = self.make_target(product, date(2019, 1, 31))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cdaweb = self.archive_file(root, target, ("mms", *product, "2019", "01"), file_name)
            spdf = self.archive_file(
                root, target, ("mms", *product, "2019", "01"), file_name,
                adapter_class=sources.SpdfSourceAdapter,
            )

        expected = Path("mms", *product, "2019", "01", file_name)
        self.assertEqual(expected, cdaweb.local_rel_path)
        self.assertEqual((*expected.parts[:-1], "mms4_fgm_srvy_l2_20190131"), cdaweb.logical_key)
        self.assertEqual(cdaweb.local_rel_path, spdf.local_rel_path)
        self.assertEqual(cdaweb.logical_key, spdf.logical_key)

    def test_cross_month_file_uses_month_from_start_timestamp(self) -> None:
        file_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.2.cdf"
        product = ("mms4", "edp", "brst", "l2", "dce")
        target = self.make_target(product, date(2019, 1, 31))
        with tempfile.TemporaryDirectory() as temp_dir:
            item = self.archive_file(
                Path(temp_dir), target, ("mms", *product, "2019", "02"), file_name
            )

        self.assertEqual(Path("mms", *product, "2019", "01", file_name), item.local_rel_path)
        self.assertEqual("2019", item.year)
        self.assertEqual("01", item.month)

    def test_remote_directory_case_does_not_change_mms_identity(self) -> None:
        file_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.2.cdf"
        product = ("mms4", "edp", "brst", "l2", "dce")
        target = self.make_target(product, date(2019, 1, 31))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            lower = self.archive_file(root, target, ("mms", *product, "2019", "01"), file_name)
            upper = self.archive_file(
                root,
                target,
                ("MMS", "MMS4", "EDP", "BRST", "L2", "DCE", "2019", "01"),
                file_name,
            )

        self.assertEqual(lower.local_rel_path, upper.local_rel_path)
        self.assertEqual(lower.logical_key, upper.logical_key)

    def test_cdaweb_lower_version_is_skipped_when_local_higher_version_exists(self) -> None:
        lower_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.2.cdf"
        higher_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.3.cdf"
        product = ("mms4", "edp", "brst", "l2", "dce")
        target = self.make_target(product, date(2019, 1, 31))
        cdf_payload = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            higher = self.archive_file(
                root, target, ("mms", *product, "2019", "01"), higher_name
            )
            local_path = root / higher.local_rel_path
            local_path.parent.mkdir(parents=True)
            local_path.write_bytes(cdf_payload)
            cdaweb = self.archive_file(
                root, target, ("mms", *product, "2019", "01"), lower_name
            )

            tasks, plan = build_tasks([cdaweb], _make_options(root))

        self.assertEqual((3, 0, 2), cdaweb.version)
        self.assertEqual(1, len(tasks))
        self.assertEqual("skip", tasks[0].action)
        self.assertEqual("本地已有完整的更高版本", tasks[0].skip_reason)
        self.assertFalse(any(task.action == "download" for task in tasks))
        self.assertEqual(1, plan.skipped_newer_exists)
        self.assertEqual(0, plan.need_download)


class ResolverCacheTests(OfflineTestCase):
    LISTING = '<html><body><a href="data.cdf">data.cdf</a> 32</body></html>'

    def make_adapter(self, root: Path, *, cache: bool):
        options = _make_options(root, cache=cache)
        return HttpDirectoryAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))

    def test_session_reuses_one_adapter_for_the_same_source_and_mission(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            options = _make_options(Path(temp_dir))
            created = object()
            with mock.patch.object(sources, "adapter_for", return_value=created) as factory:
                session = ResolverSession(options, mock.Mock(spec=logging.Logger))
                first = session.adapter("cdaweb", "mms")
                second = session.adapter("cdaweb", "mms")

            self.assertIs(created, first)
            self.assertIs(first, second)
            factory.assert_called_once()

    def test_session_reuses_archive_adapter_across_top_level_trees(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            options = _make_options(Path(temp_dir))
            created = object()
            with mock.patch.object(sources, "adapter_for", return_value=created) as factory:
                session = ResolverSession(options, mock.Mock(spec=logging.Logger))
                first = session.adapter("cdaweb", "ace")
                second = session.adapter("cdaweb", "omni")
            self.assertIs(first, second)
            factory.assert_called_once()

    def test_successful_directory_listing_is_cached_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir), cache=True)
            with mock.patch.object(adapter, "fetch_text", return_value=self.LISTING) as fetch, mock.patch.object(
                sources.time, "sleep", return_value=None
            ):
                first = adapter.list_entries("https://example.invalid/data/")
                second = adapter.list_entries("https://example.invalid/data/")

            self.assertIs(first, second)
            fetch.assert_called_once()

    def test_cache_disabled_fetches_the_same_directory_each_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir), cache=False)
            with mock.patch.object(adapter, "fetch_text", return_value=self.LISTING) as fetch, mock.patch.object(
                sources.time, "sleep", return_value=None
            ):
                adapter.list_entries("https://example.invalid/data/")
                adapter.list_entries("https://example.invalid/data/")

            self.assertEqual(2, fetch.call_count)


class ArchiveTreeTests(OfflineTestCase):
    LISTING = ResolverCacheTests.LISTING

    def make_adapter(self, root: Path, *, cache: bool = True):
        return sources.CdawebSourceAdapter(
            _make_options(root, cache=cache), ResolveStats(), mock.Mock(spec=logging.Logger)
        )

    def test_directory_listing_keeps_arbitrary_file_types(self) -> None:
        listing = """
        <a href="data.cdf">data.cdf</a> 32
        <a href="omni_min198101.asc">omni_min198101.asc</a> 13M
        <a href="table.nc">table.nc</a> 2.5K
        <a href="notes.txt">notes.txt</a> 120
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(adapter, "fetch_text", return_value=listing), mock.patch.object(
                sources.time, "sleep", return_value=None
            ):
                entries = adapter.list_entries("https://example.invalid/data/")
        self.assertEqual(
            ["data.cdf", "notes.txt", "omni_min198101.asc", "table.nc"],
            [entry.name for entry in entries],
        )
        sizes = {entry.name: entry.size for entry in entries}
        self.assertIsNone(sizes["omni_min198101.asc"])

    def test_tree_resolution_preserves_path_and_filters_monthly_ascii(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            target = UserTarget(
                ("omni", "high_res_omni", "monthly_1min"),
                "omni/high_res_omni/monthly_1min",
                None,
                None,
                date(1981, 1, 1),
                date(1981, 2, 28),
            )
            dirs = [
                DirectoryEntry("omni", "https://example.invalid/omni/", True),
                DirectoryEntry("high_res_omni", "https://example.invalid/omni/high_res_omni/", True),
                DirectoryEntry("monthly_1min", "https://example.invalid/omni/high_res_omni/monthly_1min/", True),
            ]
            files = [
                DirectoryEntry("00readme.txt", "https://example.invalid/00readme.txt", False, 100),
                DirectoryEntry("omni_min198101.asc", "https://example.invalid/omni_min198101.asc", False, 10),
                DirectoryEntry("omni_min198103.asc", "https://example.invalid/omni_min198103.asc", False, 10),
            ]
            with mock.patch.object(adapter, "match_entry", side_effect=dirs), mock.patch.object(
                adapter, "list_entries", return_value=files
            ):
                resolved = adapter.resolve_target(target)
        self.assertEqual(1, len(resolved))
        self.assertEqual(
            Path("omni/high_res_omni/monthly_1min/omni_min198101.asc"),
            resolved[0].local_rel_path,
        )
        self.assertEqual(1, adapter.stats.skipped_time_files)
        self.assertEqual(1, adapter.stats.skipped_undated_files)

    def test_exact_undated_file_is_downloadable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            target = UserTarget(
                ("ace", "documents", "notes.txt"),
                "ace/documents/notes.txt",
                None,
                None,
                date(2024, 1, 1),
                date(2024, 1, 31),
            )
            entries = [
                DirectoryEntry("ace", "https://example.invalid/ace/", True),
                DirectoryEntry("documents", "https://example.invalid/ace/documents/", True),
                DirectoryEntry("notes.txt", "https://example.invalid/ace/documents/notes.txt", False, 50),
            ]
            with mock.patch.object(adapter, "match_entry", side_effect=entries):
                resolved = adapter.resolve_target(target)
        self.assertEqual(Path("ace/documents/notes.txt"), resolved[0].local_rel_path)

    def test_compact_timestamp_and_day_of_year_are_recognized(self) -> None:
        compact = sources._file_interval("mms_data_20260101123456_v1.cdf", ())
        doy = sources._path_interval(("mission", "2024", "060"))
        self.assertEqual((date(2026, 1, 1), date(2026, 1, 1)), compact)
        self.assertEqual((date(2024, 2, 29), date(2024, 2, 29)), doy)

    def test_failed_directory_listing_is_not_cached(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir), cache=True)
            with mock.patch.object(
                adapter,
                "fetch_text",
                side_effect=(SourceUnavailable("temporary"), self.LISTING),
            ) as fetch, mock.patch.object(sources.time, "sleep", return_value=None):
                with self.assertRaises(SourceUnavailable):
                    adapter.list_entries("https://example.invalid/data/")
                entries = adapter.list_entries("https://example.invalid/data/")

            self.assertEqual(1, len(entries))
            self.assertEqual(2, fetch.call_count)


class SourceResponseValidationTests(OfflineTestCase):
    def test_transient_directory_http_error_is_retried_before_switching_source(self) -> None:
        requests = 0

        def callback(handler):
            nonlocal requests
            requests += 1
            if requests == 1:
                send_response(handler, 503, b"")
            else:
                send_response(handler, 200, b'<a href="data.cdf">data.cdf</a> 32', content_type="text/html")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            raw = dict(DEFAULT_TREE_OPTIONS)
            raw.update(
                {
                    "download_dir": temp_dir,
                    "source_priority": ["spdf", "cdaweb"],
                    "max_concurrent": 1,
                    "max_retries": 2,
                    "timeout_seconds": 1,
                    "confirm_before_download": False,
                    "resume": True,
                    "overwrite_lower_version": True,
                    "progress": False,
                    "cache_remote_listing": True,
                }
            )
            adapter = sources.CdawebSourceAdapter(
                validate_options(raw), ResolveStats(), mock.Mock(spec=logging.Logger)
            )
            with mock.patch.object(sources.time, "sleep", return_value=None):
                entries = adapter.list_entries(server.url + "/")

            self.assertEqual(2, requests)
            self.assertEqual(["data.cdf"], [entry.name for entry in entries])

    def test_permanent_directory_http_error_does_not_switch_source(self) -> None:
        def callback(handler):
            send_response(handler, 403, b"")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            adapter = sources.CdawebSourceAdapter(
                _make_options(Path(temp_dir)), ResolveStats(), mock.Mock(spec=logging.Logger)
            )
            with self.assertRaises(ResolveError) as caught:
                adapter.fetch_text(server.url)
            self.assertNotIsInstance(caught.exception, SourceUnavailable)

    def test_http_directory_json_response_is_source_unavailable(self) -> None:
        def callback(handler):
            send_response(handler, 200, b'{"error":"maintenance"}', content_type="application/json")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            adapter = sources.CdawebSourceAdapter(
                _make_options(Path(temp_dir)),
                ResolveStats(),
                mock.Mock(spec=logging.Logger),
            )
            with self.assertRaises(SourceUnavailable):
                adapter.fetch_text(server.url)

