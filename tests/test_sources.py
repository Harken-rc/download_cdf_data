from __future__ import annotations

import logging
import json
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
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
    select_latest_remote,
)
from lasp_limiter import LaspCooldown, LaspRequestLimiter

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
            "lasp_min_request_interval_seconds": 0,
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


class MmsOfficialApiTests(OfflineTestCase):
    def make_adapter(self, root: Path):
        return sources.MmsOfficialSourceAdapter(
            _make_options(root),
            ResolveStats(),
            mock.Mock(spec=logging.Logger),
            LaspRequestLimiter(0),
        )

    @staticmethod
    def make_target(
        spacecraft: str,
        instrument: str,
        descriptor: str | None = None,
    ) -> UserTarget:
        parts = ("mms", spacecraft, instrument, "brst", "l2")
        if descriptor is not None:
            parts = (*parts, descriptor)
        return UserTarget(
            parts=parts,
            user_path="/".join(parts),
            year=None,
            month=None,
            start_date=date(2020, 8, 1),
            end_date=date(2020, 8, 31),
        )

    def query(self, adapter, target) -> dict[str, list[str]]:
        return parse_qs(urlparse(adapter.query_url(adapter.file_names_api, target)).query)

    def test_edp_query_uses_exact_product_and_exclusive_api_end_date(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            query = self.query(adapter, self.make_target("mms1", "edp", "dce"))
        self.assertEqual(
            {
                "sc_id": ["mms1"],
                "instrument_id": ["edp"],
                "data_rate_mode": ["brst"],
                "data_level": ["l2"],
                "descriptor": ["dce"],
                "start_date": ["2020-08-01"],
                "end_date": ["2020-09-01"],
            },
            query,
        )

    def test_fgm_query_does_not_invent_a_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            query = self.query(adapter, self.make_target("mms1", "fgm"))
        self.assertNotIn("descriptor", query)
        self.assertEqual(["fgm"], query["instrument_id"])

    def test_fpi_des_and_dis_descriptors_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            cases = (("mms2", "des-moms"), ("mms3", "dis-moms"))
            for spacecraft, descriptor in cases:
                with self.subTest(spacecraft=spacecraft, descriptor=descriptor):
                    query = self.query(adapter, self.make_target(spacecraft, "fpi", descriptor))
                    self.assertEqual([spacecraft], query["sc_id"])
                    self.assertEqual([descriptor], query["descriptor"])

    def test_explicit_day_path_is_converted_to_one_day_query(self) -> None:
        parts = ("mms", "mms1", "edp", "brst", "l2", "dce", "2020", "08", "01")
        target = UserTarget(parts, "/".join(parts), None, None)
        with tempfile.TemporaryDirectory() as temp_dir:
            query = self.query(self.make_adapter(Path(temp_dir)), target)
        self.assertEqual(["2020-08-01"], query["start_date"])
        self.assertEqual(["2020-08-02"], query["end_date"])
        self.assertEqual(["dce"], query["descriptor"])

    def test_explicit_file_path_adds_file_constraint(self) -> None:
        file_name = "mms1_edp_brst_l2_dce_20200801075533_v3.0.1.cdf"
        parts = ("mms", "mms1", "edp", "brst", "l2", "dce", "2020", "08", "01", file_name)
        target = UserTarget(parts, "/".join(parts), None, None)
        with tempfile.TemporaryDirectory() as temp_dir:
            query = self.query(self.make_adapter(Path(temp_dir)), target)
        self.assertEqual([file_name], query["file"])
        self.assertEqual(["2020-08-01"], query["start_date"])
        self.assertEqual(["2020-08-02"], query["end_date"])

    def test_api_results_become_direct_public_data_remote_files(self) -> None:
        file_name = "mms1_edp_brst_l2_dce_20200801075533_v3.0.1.cdf"
        api_path = f"mms/data/mms1/edp/brst/l2/dce/2020/08/01/{file_name}"
        info = json.dumps({
            "files": [{"file_name": file_name, "file_size": 44927892}],
            "files_were_truncated": False,
        })
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(adapter, "_fetch_api_text", side_effect=[api_path, info]):
                files = adapter.resolve_target(self.make_target("mms1", "edp", "dce"))

        self.assertEqual(1, len(files))
        item = files[0]
        self.assertEqual("official", item.source)
        self.assertEqual("mms", item.mission)
        self.assertEqual("mms1", item.spacecraft)
        self.assertEqual("2020", item.year)
        self.assertEqual("08", item.month)
        self.assertEqual("3.0.1", item.version_text)
        self.assertEqual((3, 0, 1), item.version)
        self.assertEqual(44927892, item.size)
        self.assertEqual(Path("mms/mms1/edp/brst/l2/dce/2020/08") / file_name, item.local_rel_path)
        self.assertEqual(
            f"https://lasp.colorado.edu/mms/sdc/public/data/mms1/edp/brst/l2/dce/2020/08/01/{file_name}",
            item.remote_url,
        )

    def test_latest_version_selection_is_unchanged_for_api_results(self) -> None:
        base = "mms1_fpi_brst_l2_des-moms_20200801075533"
        names = [f"{base}_v3.0.0.cdf", f"{base}_v3.0.1.cdf"]
        api_paths = ",".join(f"mms/data/mms1/fpi/brst/l2/des-moms/2020/08/01/{name}" for name in names)
        info = json.dumps({"files": [{"file_name": name, "file_size": 10} for name in names]})
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(adapter, "_fetch_api_text", side_effect=[api_paths, info]):
                files = adapter.resolve_target(self.make_target("mms1", "fpi", "des-moms"))
            selected = select_latest_remote(files, adapter.stats)

        self.assertEqual([names[1]], [item.file_name for item in selected])
        self.assertEqual(1, adapter.stats.remote_lower_versions_skipped)

    def test_truncated_result_is_rejected_with_target_and_date_range(self) -> None:
        file_name = "mms1_edp_brst_l2_dce_20200801075533_v3.0.1.cdf"
        info = json.dumps({
            "files": [{
                "file_name": file_name,
                "file_size": 44927892,
                "timetag": "2020-08-01T07:55:33",
                "modified_date": "2021-01-12T08:38:12",
            }],
            "files_were_truncated": True,
        })
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(adapter, "_fetch_api_text", side_effect=[file_name, info]):
                with self.assertRaises(ResolveError) as caught:
                    adapter.resolve_target(self.make_target("mms1", "edp", "dce"))

        message = str(caught.exception)
        self.assertIn("mms/mms1/edp/brst/l2/dce", message)
        self.assertIn("2020-08-01 -> 2020-08-31", message)
        self.assertIn("结果被截断", message)
        self.assertIn("不能生成完整的下载计划", message)

    def test_file_names_and_file_info_mismatch_is_rejected(self) -> None:
        name_from_paths = "mms1_fgm_brst_l2_20200801075533_v5.253.0.cdf"
        name_from_info = "mms1_fgm_brst_l2_20200801080023_v5.253.0.cdf"
        api_path = f"mms/data/mms1/fgm/brst/l2/2020/08/01/{name_from_paths}"
        info = json.dumps({"files": [{"file_name": name_from_info, "file_size": 10}]})
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(adapter, "_fetch_api_text", side_effect=[api_path, info]):
                with self.assertRaises(SourceUnavailable):
                    adapter.resolve_target(self.make_target("mms1", "fgm"))

    def test_time_range_is_sent_to_api_before_any_directory_discovery(self) -> None:
        requested: list[str] = []

        def api_response(url: str) -> str:
            requested.append(url)
            return "" if "file_names" in url else json.dumps({"files": []})

        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(adapter, "_fetch_api_text", side_effect=api_response), mock.patch.object(
                adapter, "list_entries", side_effect=AssertionError("MMS API discovery must not browse HTML directories")
            ):
                with self.assertRaises(DateTargetUnavailable):
                    adapter.resolve_target(self.make_target("mms1", "edp", "dce"))

        self.assertEqual(2, len(requested))
        for url in requested:
            query = parse_qs(urlparse(url).query)
            self.assertEqual(["2020-08-01"], query["start_date"])
            self.assertEqual(["2020-09-01"], query["end_date"])
            self.assertNotIn("2019", url)
            self.assertNotIn("2021", url)

    def test_file_names_html_content_type_is_validated_by_path_structure(self) -> None:
        file_name = "mms1_fgm_brst_l2_20200801075533_v5.253.0.cdf"
        body = f"mms/data/mms1/fgm/brst/l2/2020/08/01/{file_name}".encode()

        def callback(handler):
            send_response(handler, 200, body, content_type="text/html; charset=utf-8")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            adapter = self.make_adapter(Path(temp_dir))
            self.assertEqual(body.decode(), adapter._fetch_api_text(server.url))

    def test_identical_successful_api_query_is_cached(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.headers = {"Content-Type": "text/plain"}
        response.read.return_value = b"file.cdf"
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            with mock.patch.object(sources.urllib.request, "urlopen", return_value=response) as urlopen:
                first = adapter._fetch_api_text(adapter.file_names_api)
                second = adapter._fetch_api_text(adapter.file_names_api)
        self.assertEqual("file.cdf", first)
        self.assertEqual(first, second)
        urlopen.assert_called_once()

    def test_discovery_429_uses_global_limiter_before_retrying_same_source(self) -> None:
        limiter = mock.Mock(spec=LaspRequestLimiter)
        limiter.record_429.return_value = LaspCooldown(
            120.0,
            "120",
            True,
            datetime(2026, 9, 2, 13, 2, tzinfo=timezone.utc),
            1,
        )
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.headers = {"Content-Type": "text/plain"}
        response.read.return_value = b"file.cdf"
        error = sources.urllib.error.HTTPError(
            "https://lasp.colorado.edu/test",
            429,
            "Too Many Requests",
            {"Retry-After": "120"},
            None,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            raw = dict(DEFAULT_TREE_OPTIONS)
            raw.update(
                {
                    "download_dir": temp_dir,
                    "source_priority": ["official"],
                    "max_concurrent": 1,
                    "max_retries": 2,
                    "timeout_seconds": 1,
                    "confirm_before_download": False,
                    "resume": True,
                    "overwrite_lower_version": True,
                    "progress": False,
                    "cache_remote_listing": True,
                    "lasp_min_request_interval_seconds": 0,
                }
            )
            adapter = sources.MmsOfficialSourceAdapter(
                validate_options(raw),
                ResolveStats(),
                mock.Mock(spec=logging.Logger),
                limiter,
            )
            with mock.patch.object(
                sources.urllib.request,
                "urlopen",
                side_effect=[error, response],
            ), mock.patch.object(sources.time, "sleep") as sleep:
                text = adapter._fetch_api_text(adapter.file_info_api)

        self.assertEqual("file.cdf", text)
        limiter.record_429.assert_called_once_with("120")
        self.assertEqual(2, limiter.acquire.call_count)
        self.assertEqual(2, limiter.release.call_count)
        sleep.assert_not_called()


class MmsUnifiedLayoutTests(OfflineTestCase):
    @staticmethod
    def make_target(product_parts: tuple[str, ...], day: date) -> UserTarget:
        parts = ("mms", *product_parts)
        return UserTarget(parts, "/".join(parts), None, None, day, day)

    @staticmethod
    def official_file(root: Path, target: UserTarget, api_path: str, file_name: str):
        adapter = sources.MmsOfficialSourceAdapter(
            _make_options(root),
            ResolveStats(),
            mock.Mock(spec=logging.Logger),
            LaspRequestLimiter(0),
        )
        info = json.dumps({"files": [{"file_name": file_name, "file_size": 10}]})
        with mock.patch.object(adapter, "_fetch_api_text", side_effect=[api_path, info]):
            return adapter.resolve_target(target)[0]

    @staticmethod
    def archive_file(
        root: Path,
        target: UserTarget,
        rel_parts: tuple[str, ...],
        file_name: str,
    ):
        adapter = sources.CdawebSourceAdapter(
            _make_options(root), ResolveStats(), mock.Mock(spec=logging.Logger)
        )
        entry = DirectoryEntry(file_name, f"https://example.invalid/{file_name}", False, 10)
        interval = sources._file_interval(file_name, rel_parts)
        return adapter._remote_file(entry, rel_parts, target, explicit=False, interval=interval)

    def test_brst_official_and_cdaweb_share_path_and_logical_key(self) -> None:
        file_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.2.cdf"
        product = ("mms4", "edp", "brst", "l2", "dce")
        target = self.make_target(product, date(2019, 1, 31))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            official = self.official_file(
                root,
                target,
                f"mms/data/{'/'.join(product)}/2019/01/31/{file_name}",
                file_name,
            )
            cdaweb = self.archive_file(root, target, ("mms", *product, "2019", "01"), file_name)

        expected = Path("mms", *product, "2019", "01", file_name)
        expected_key = (*expected.parts[:-1], "mms4_edp_brst_l2_dce_20190131235953")
        self.assertEqual(expected, official.local_rel_path)
        self.assertEqual(official.local_rel_path, cdaweb.local_rel_path)
        self.assertEqual(expected_key, official.logical_key)
        self.assertEqual(official.logical_key, cdaweb.logical_key)

    def test_srvy_eight_digit_date_is_identical_across_sources(self) -> None:
        file_name = "mms4_fgm_srvy_l2_20190131_v5.0.0.cdf"
        product = ("mms4", "fgm", "srvy", "l2")
        target = self.make_target(product, date(2019, 1, 31))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            official = self.official_file(
                root,
                target,
                f"mms/data/{'/'.join(product)}/2019/01/{file_name}",
                file_name,
            )
            cdaweb = self.archive_file(root, target, ("mms", *product, "2019", "01"), file_name)

        self.assertEqual(official.local_rel_path, cdaweb.local_rel_path)
        self.assertEqual(official.logical_key, cdaweb.logical_key)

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

    def test_cdaweb_lower_version_is_skipped_when_official_higher_version_exists(self) -> None:
        lower_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.2.cdf"
        higher_name = "mms4_edp_brst_l2_dce_20190131235953_v3.0.3.cdf"
        product = ("mms4", "edp", "brst", "l2", "dce")
        target = self.make_target(product, date(2019, 1, 31))
        cdf_payload = b"\xcd\xf3\x00\x01\x00\x00\xff\xff" + (b"\x00" * 24)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            official = self.official_file(
                root,
                target,
                f"mms/data/{'/'.join(product)}/2019/01/31/{higher_name}",
                higher_name,
            )
            local_path = root / official.local_rel_path
            local_path.parent.mkdir(parents=True)
            local_path.write_bytes(cdf_payload)
            cdaweb = self.archive_file(
                root, target, ("mms", *product, "2019", "01"), lower_name
            )

            tasks, plan = build_tasks([cdaweb], _make_options(root))

        self.assertEqual("3.0.2", cdaweb.version_text)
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


class NmdbSourceAdapterTests(OfflineTestCase):
    def make_target(
        self,
        station: str = "OULU",
        start: date = date(2012, 3, 5),
        end: date = date(2012, 3, 12),
    ) -> UserTarget:
        parts = ("nmdb", "1h", "corr_for_efficiency", station)
        return UserTarget(parts, "/".join(parts), None, None, start, end)

    def make_adapter(self, download_dir: Path):
        return sources.NmdbSourceAdapter(
            _make_options(download_dir),
            ResolveStats(),
            mock.Mock(spec=logging.Logger),
        )

    def test_url_contains_required_nmdb_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = sources.adapter_for(
                "official",
                "nmdb",
                _make_options(Path(temp_dir)),
                ResolveStats(),
                mock.Mock(spec=logging.Logger),
            )
            self.assertIsInstance(adapter, sources.NmdbSourceAdapter)
            remote = adapter.resolve_target(self.make_target())[0]

        parsed = urlparse(remote.remote_url)
        query = parse_qs(parsed.query)
        self.assertEqual("https", parsed.scheme)
        self.assertEqual("www.nmdb.eu", parsed.netloc)
        self.assertEqual("/nest/draw_graph.php", parsed.path)
        self.assertIn("stations[]=OULU", remote.remote_url)
        self.assertEqual(["1"], query["wget"])
        self.assertEqual(["OULU"], query["stations[]"])
        self.assertEqual(["ascii"], query["output"])
        self.assertEqual(["1h"], query["tabchoice"])
        self.assertEqual(["corr_for_efficiency"], query["dtype"])
        self.assertEqual(["bydate"], query["date_choice"])
        self.assertEqual(["0"], query["yunits"])
        self.assertEqual(["2012", "3", "5", "0", "0"], [
            query["start_year"][0], query["start_month"][0], query["start_day"][0],
            query["start_hour"][0], query["start_min"][0],
        ])
        self.assertEqual(["2012", "3", "12", "23", "59"], [
            query["end_year"][0], query["end_month"][0], query["end_day"][0],
            query["end_hour"][0], query["end_min"][0],
        ])

    def test_cross_year_range_is_split_and_clipped(self) -> None:
        target = self.make_target(start=date(2011, 8, 1), end=date(2013, 2, 3))
        with tempfile.TemporaryDirectory() as temp_dir:
            files = self.make_adapter(Path(temp_dir)).resolve_target(target)

        self.assertEqual(["2011", "2012", "2013"], [item.year for item in files])
        bounds = []
        for item in files:
            query = parse_qs(urlparse(item.remote_url).query)
            bounds.append((
                query["start_year"][0], query["start_month"][0], query["start_day"][0],
                query["end_year"][0], query["end_month"][0], query["end_day"][0],
            ))
        self.assertEqual(
            [
                ("2011", "8", "1", "2011", "12", "31"),
                ("2012", "1", "1", "2012", "12", "31"),
                ("2013", "1", "1", "2013", "2", "3"),
            ],
            bounds,
        )
        self.assertEqual(
            Path("nmdb/1h/corr_for_efficiency/OULU/nmdb_OULU_1h_corr_for_efficiency_2012.txt"),
            files[1].local_rel_path,
        )
        self.assertEqual("official", files[1].source)
        self.assertEqual("nmdb", files[1].mission)
        self.assertIsNone(files[1].spacecraft)
        self.assertIsNone(files[1].month)
        self.assertIsNone(files[1].size)
        self.assertIsNone(files[1].version)
        self.assertIsNone(files[1].version_text)

    def test_html_response_is_retried_and_not_committed(self) -> None:
        requests = 0
        range_headers: list[str | None] = []

        def callback(handler):
            nonlocal requests
            requests += 1
            range_headers.append(handler.headers.get("Range"))
            send_response(handler, 200, b"<html>temporary error</html>", content_type="text/html")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            options = _make_options(Path(temp_dir))
            adapter = sources.NmdbSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            adapter.endpoint = server.url
            remote = adapter.resolve_target(self.make_target())[0]
            task = build_tasks([remote], options)[0][0]
            task.temp_path.parent.mkdir(parents=True, exist_ok=True)
            task.temp_path.write_bytes(b"old partial response")
            downloads._write_resume_metadata(task.temp_path, task.remote_url, "ETag", '"old"')
            logger = mock.Mock(spec=logging.Logger)
            with mock.patch.object(downloads, "retry_wait", return_value=0), self.assertRaises(
                downloads.TransientDownloadError
            ):
                downloads.download_from_url(
                    task,
                    task.remote_url,
                    task.size,
                    task.source,
                    options,
                    SimpleNamespace(print=lambda *_args, **_kwargs: None),
                    logger,
                    attempt_limit=2,
                    nmdb_limiter=downloads.NmdbRequestLimiter(0),
                )

            self.assertEqual(2, requests)
            self.assertEqual([None, None], range_headers)
            self.assertFalse(task.local_path.exists())
            self.assertFalse(task.temp_path.exists())
            self.assertFalse(downloads._resume_metadata_path(task.temp_path).exists())

    def test_header_only_response_is_kept_with_warning(self) -> None:
        body = (
            b"#_____________ QUERY RESULTS SUMMARY ____________________________________\n"
            b"#\n#      STATION: OULU\n"
        )

        def callback(handler):
            send_response(handler, 200, body, content_type="text/plain")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            options = _make_options(Path(temp_dir))
            adapter = sources.NmdbSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            adapter.endpoint = server.url
            remote = adapter.resolve_target(self.make_target())[0]
            task = build_tasks([remote], options)[0][0]
            logger = mock.Mock(spec=logging.Logger)
            written = downloads.download_from_url(
                task,
                task.remote_url,
                task.size,
                task.source,
                options,
                SimpleNamespace(print=lambda *_args, **_kwargs: None),
                logger,
                nmdb_limiter=downloads.NmdbRequestLimiter(0),
            )

            self.assertEqual(len(body), written)
            self.assertEqual(body, task.local_path.read_bytes())
            warning_messages = [str(call.args[0]) for call in logger.warning.call_args_list]
            self.assertTrue(any("台站 OULU 年份 2012 无数据行" in text for text in warning_messages))

    def test_nmdb_downloads_are_forced_to_one_worker(self) -> None:
        active = 0
        peak_active = 0
        lock = threading.Lock()
        body = (
            b"#_____________ QUERY RESULTS SUMMARY ____________________________________\n"
            b"2012-01-01 00:00:00; 95.541\n"
        )

        def callback(handler):
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            try:
                time.sleep(0.1)
                send_response(handler, 200, body, content_type="text/plain")
            finally:
                with lock:
                    active -= 1

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            raw = dict(DEFAULT_TREE_OPTIONS)
            raw.update(
                {
                    "download_dir": temp_dir,
                    "source_priority": ["official"],
                    "max_concurrent": 5,
                    "max_retries": 1,
                    "timeout_seconds": 2,
                    "confirm_before_download": False,
                    "resume": True,
                    "overwrite_lower_version": False,
                    "progress": False,
                    "cache_remote_listing": True,
                    "nmdb_min_request_interval_seconds": 0,
                }
            )
            options = validate_options(raw)
            adapter = sources.NmdbSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            adapter.endpoint = server.url
            remote = adapter.resolve_target(
                self.make_target(start=date(2012, 12, 31), end=date(2013, 1, 1))
            )
            tasks = build_tasks(remote, options)[0]
            summary = downloads.execute_downloads(
                tasks,
                options,
                SimpleNamespace(print=lambda *_args, **_kwargs: None),
                mock.Mock(spec=logging.Logger),
                nmdb_limiter=downloads.NmdbRequestLimiter(0),
            )

            self.assertEqual(2, summary.downloaded)
            self.assertEqual(1, peak_active)

    def test_no_data_html_is_skipped_without_retry(self) -> None:
        requests = 0
        body = (
            b"<span class='message'>Sorry, no data available<br></span>"
            b"<input type='button' name='back' value='Back' onClick='history.back()'>"
        )

        def callback(handler):
            nonlocal requests
            requests += 1
            send_response(handler, 200, body, content_type="text/html")

        with tempfile.TemporaryDirectory() as temp_dir, LocalHTTPServer(callback) as server:
            raw = dict(DEFAULT_TREE_OPTIONS)
            raw.update(
                {
                    "download_dir": temp_dir,
                    "source_priority": ["official"],
                    "max_concurrent": 1,
                    "max_retries": 5,
                    "timeout_seconds": 2,
                    "confirm_before_download": False,
                    "resume": True,
                    "overwrite_lower_version": False,
                    "progress": False,
                    "cache_remote_listing": True,
                    "nmdb_min_request_interval_seconds": 0,
                }
            )
            options = validate_options(raw)
            adapter = sources.NmdbSourceAdapter(options, ResolveStats(), mock.Mock(spec=logging.Logger))
            adapter.endpoint = server.url
            remote = adapter.resolve_target(
                self.make_target(station="SOPO", start=date(2009, 8, 1), end=date(2009, 12, 31))
            )[0]
            task = build_tasks([remote], options)[0][0]
            with mock.patch.object(downloads, "retry_wait", return_value=0):
                result = downloads.execute_task(
                    task,
                    options,
                    SimpleNamespace(print=lambda *_args, **_kwargs: None),
                    mock.Mock(spec=logging.Logger),
                    threading.Event(),
                    nmdb_limiter=downloads.NmdbRequestLimiter(0),
                )

            self.assertEqual("skipped", result.status)
            self.assertEqual("NMDB 该时段无数据", result.message)
            self.assertEqual(1, requests)
            self.assertFalse(task.local_path.exists())
            self.assertFalse(task.temp_path.exists())

    def test_invalid_station_code_is_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            adapter = self.make_adapter(Path(temp_dir))
            for station in ("oulu", "AB", "TOOLONG"):
                with self.subTest(station=station), self.assertRaises(ConfigError):
                    adapter.resolve_target(self.make_target(station=station))
