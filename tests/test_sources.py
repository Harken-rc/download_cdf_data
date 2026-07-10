from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sources
from config import DOWNLOAD_OPTIONS
from core import DirectoryEntry, ResolveStats, UserTarget, validate_options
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
    raw = dict(DOWNLOAD_OPTIONS)
    raw.update(
        {
            "download_dir": str(download_dir),
            "source_priority": ["cdaweb", "official"],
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

    def make_target(self):
        return UserTarget(
            parts=("mms", "mms1", "mec", "srvy", "l2", "epht89q", "2024", "01"),
            user_path="mms/mms1/mec/srvy/l2/epht89q/2024/01",
            year="2024",
            month="01",
        )

    def make_remote(self):
        return SimpleNamespace(version=None, local_rel_path=Path("mms/mms1/data.cdf"))

    def resolve_with(self, adapters: dict[str, _Adapter], options, *, console=None):
        requested_sources: list[str] = []

        def factory(source, *_args, **_kwargs):
            requested_sources.append(source)
            return adapters[source]

        with mock.patch.object(sources, "adapter_for", side_effect=factory):
            result = resolve_targets(
                [self.make_target()],
                options,
                mock.Mock(spec=logging.Logger),
                console=console,
            )
        return result, requested_sources

    def test_cdaweb_success_does_not_touch_official(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            remote = self.make_remote()
            cdaweb = _Adapter([remote])
            official = _Adapter([self.make_remote()])

            (resolved, _stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "official": official},
                self.make_options(Path(temp_dir)),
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
                console=console,
            )
            console.print.assert_not_called()

    def test_source_unavailable_is_the_only_condition_that_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            remote = self.make_remote()
            cdaweb = _Adapter(error=SourceUnavailable("temporary listing failure"))
            official = _Adapter([remote])

            (resolved, _stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "official": official},
                self.make_options(Path(temp_dir)),
            )

            self.assertEqual([remote], resolved)
            self.assertEqual(["cdaweb", "official"], requested)
            self.assertEqual(1, official.calls)

    def test_date_target_unavailable_does_not_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cdaweb = _Adapter(error=DateTargetUnavailable("no files in requested month"))
            official = _Adapter([self.make_remote()])

            (resolved, stats), requested = self.resolve_with(
                {"cdaweb": cdaweb, "official": official},
                self.make_options(Path(temp_dir)),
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
                )

            self.assertEqual(0, official.calls)

    def test_primary_network_failure_plus_fallback_no_data_is_not_a_clean_skip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cdaweb = _Adapter(error=SourceUnavailable("network down"))
            official = _Adapter(error=DateTargetUnavailable("no files"))
            with self.assertRaises(ResolveError):
                self.resolve_with(
                    {"cdaweb": cdaweb, "official": official},
                    self.make_options(Path(temp_dir)),
                )
            self.assertEqual(1, official.calls)

    def test_primary_network_failure_plus_empty_fallback_is_not_a_clean_skip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cdaweb = _Adapter(error=SourceUnavailable("network down"))
            official = _Adapter([])
            with self.assertRaises(ResolveError):
                self.resolve_with(
                    {"cdaweb": cdaweb, "official": official},
                    self.make_options(Path(temp_dir)),
                )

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
                "match_dir",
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
                "match_dir",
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
