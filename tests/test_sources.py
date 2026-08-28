from __future__ import annotations

import logging
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sources
from core import DEFAULT_TREE_OPTIONS, DirectoryEntry, ResolveStats, SourceGroupUnavailable, UserTarget, validate_options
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
            "source_priority": ["spdf", "cdaweb", "official"],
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
            official = _Adapter([self.make_remote()])

            (resolved, _stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "official": official},
                self.make_options(Path(temp_dir)),
                "cdaweb",
            )

            self.assertEqual([remote], resolved)
            self.assertEqual(["cdaweb"], requested)
            self.assertEqual(0, official.calls)

    def test_progress_false_suppresses_per_target_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            console = mock.Mock()
            self.resolve_with(
                {"cdaweb": _Adapter([self.make_remote()]), "official": _Adapter([])},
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
            official = _Adapter([self.make_remote()])

            (resolved, stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "official": official},
                self.make_options(Path(temp_dir)),
                "cdaweb",
            )

            self.assertEqual([], resolved)
            self.assertEqual(["cdaweb"], requested)
            self.assertEqual(0, official.calls)
            self.assertEqual(1, stats.skipped_date_targets)

    def test_path_resolution_error_does_not_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cdaweb = _Adapter(error=ResolveError("ambiguous configured product path"))
            official = _Adapter([self.make_remote()])

            with self.assertRaises(ResolveError):
                self.resolve_with(
                    {"cdaweb": cdaweb, "official": official},
                    self.make_options(Path(temp_dir)),
                    "cdaweb",
                )

            self.assertEqual(0, official.calls)

    def test_spdf_uses_the_permanent_archive_host(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = sources.SpdfSourceAdapter(
                self.make_options(Path(temp_dir)), ResolveStats(), mock.Mock(spec=logging.Logger)
            )
            self.assertEqual("https://spdf.gsfc.nasa.gov/pub/data", adapter.root_url)

    def test_official_day_directories_are_flattened_into_the_local_month(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = sources.MmsOfficialSourceAdapter(
                self.make_options(Path(temp_dir)), ResolveStats(), mock.Mock(spec=logging.Logger)
            )
            target = UserTarget(
                parts=("mms", "mms2", "fgm", "brst", "l2", "2022", "12"),
                user_path="mms/mms2/fgm/brst/l2/2022/12",
                year="2022",
                month="12",
            )
            prefix = [
                DirectoryEntry(name, f"https://example.invalid/{name}/", True)
                for name in ("mms2", "fgm", "brst", "l2", "2022")
            ]
            month = DirectoryEntry("12", "https://example.invalid/2022/12/", True)
            day = DirectoryEntry("13", "https://example.invalid/2022/12/13/", True)
            file_entry = DirectoryEntry(
                "mms2_fgm_brst_l2_20221213123453_v5.377.0.cdf",
                "https://example.invalid/2022/12/13/mms2_fgm_brst_l2_20221213123453_v5.377.0.cdf",
                False,
                123,
            )
            with mock.patch.object(adapter, "match_dir", side_effect=prefix), mock.patch.object(
                adapter, "list_dirs", return_value=[month]
            ), mock.patch.object(adapter, "list_entries", side_effect=[[day], [file_entry]]):
                files = adapter.resolve_target(target)

            self.assertEqual(1, len(files))
            self.assertEqual(
                Path("mms/mms2/fgm/brst/l2/2022/12") / file_entry.name,
                files[0].local_rel_path,
            )
            self.assertEqual(day.url, files[0].resolved_remote_dir)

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
        self.assertEqual(13 * 1024 * 1024, sizes["omni_min198101.asc"])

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
                    "source_priority": ["spdf", "cdaweb", "official"],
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

    def test_csa_json_or_invalid_csv_schema_is_source_unavailable(self) -> None:
        cases = (
            ("application/json", b'{"error":"maintenance"}'),
            ("text/csv", b"unexpected,column\n1,2\n"),
        )
        for content_type, body in cases:
            with self.subTest(content_type=content_type):
                def callback(handler, content_type=content_type, body=body):
                    send_response(handler, 200, body, content_type=content_type)

                with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
                    adapter = sources.EsaCsaSourceAdapter(
                        _make_options(Path(temp_dir)),
                        ResolveStats(),
                        mock.Mock(spec=logging.Logger),
                    )
                    adapter.tap_url = server.url
                    with self.assertRaises(SourceUnavailable):
                        adapter.fetch_csv("SELECT 1")
